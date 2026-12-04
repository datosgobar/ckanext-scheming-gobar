import datetime
import logging
from ckan.plugins import toolkit

log = logging.getLogger(__name__)

# ===========================================================================
# CONSTANTES
# ===========================================================================

# Tipos de distribución que se consideran "datos" (prioridad 1)
DATASET_DISTRIBUTION_TYPES = {
    'http://purl.org/dc/dcmitype/Dataset',
    'http://purl.org/dc/dcmitype/Dataset#geographic',
}

# Mapeo de accrualPeriodicity (valores del yaml) → tolerancia.
# Si pasó más que la tolerancia → desactualizado; más del doble → sin mantenimiento.
# None = eventual → siempre vigente
PERIOD_TOLERANCE = {
    'http://publications.europa.eu/resource/authority/frequency/CONT': datetime.timedelta(days=30),
    'http://publications.europa.eu/resource/authority/frequency/HOURLY': datetime.timedelta(days=30),
    'http://publications.europa.eu/resource/authority/frequency/DAILY': datetime.timedelta(days=30),
    'http://publications.europa.eu/resource/authority/frequency/WEEKLY': datetime.timedelta(days=30),
    'http://publications.europa.eu/resource/authority/frequency/BIWEEKLY': datetime.timedelta(days=30),
    'http://publications.europa.eu/resource/authority/frequency/MONTHLY': datetime.timedelta(days=30),
    'http://publications.europa.eu/resource/authority/frequency/BIMONTHLY': datetime.timedelta(days=60),
    'http://publications.europa.eu/resource/authority/frequency/QUARTERLY': datetime.timedelta(days=90),
    'http://publications.europa.eu/resource/authority/frequency/ANNUAL_3': datetime.timedelta(days=120),
    'http://publications.europa.eu/resource/authority/frequency/ANNUAL_2': datetime.timedelta(days=180),
    'http://publications.europa.eu/resource/authority/frequency/ANNUAL': datetime.timedelta(days=365),
    'http://publications.europa.eu/resource/authority/frequency/BIENNIAL': datetime.timedelta(days=365 * 2),
    'http://publications.europa.eu/resource/authority/frequency/QUADRENNIAL': datetime.timedelta(days=365 * 4),
    'http://publications.europa.eu/resource/authority/frequency/DECENNIAL': datetime.timedelta(days=365 * 10),
    'http://publications.europa.eu/resource/authority/frequency/IRREG': None,  # eventual
}

# El schema (ckan_dataset_datgobar.yaml) guarda la periodicidad como código
# ISO 8601 del perfil datos.gob.ar (R/P1D, R/P1M, eventual...). Se mapean a la
# URI EU equivalente (mismo mapeo que label_to_value_mapping.json del
# harvester) para que ambas formas tengan tolerancia.
# "sin especificar" queda afuera a propósito → STATUS_SIN_DETERMINAR.
_EU_FREQ = 'http://publications.europa.eu/resource/authority/frequency/'
_ISO_TO_EU_FREQ = {
    'R/PT1S': 'CONT',
    'R/PT1M': 'CONT',
    'R/PT1H': 'HOURLY',
    'R/P1D': 'DAILY',
    'R/P1W': 'WEEKLY',
    'R/P0.5M': 'BIWEEKLY',
    'R/P1M': 'MONTHLY',
    'R/P2M': 'BIMONTHLY',
    'R/P3M': 'QUARTERLY',
    'R/P4M': 'ANNUAL_3',
    'R/P6M': 'ANNUAL_2',
    'R/P1Y': 'ANNUAL',
    'R/P2Y': 'BIENNIAL',
    'R/P4Y': 'QUADRENNIAL',
    'R/P10Y': 'DECENNIAL',
    'eventual': 'IRREG',
}
PERIOD_TOLERANCE.update({
    iso: PERIOD_TOLERANCE[_EU_FREQ + eu] for iso, eu in _ISO_TO_EU_FREQ.items()
})

# Valores de status del yaml
STATUS_VIGENTE = 'http://purl.org/adms/status/Completed'
STATUS_DESACTUALIZADO = 'http://purl.org/adms/status/Deprecated'
STATUS_SIN_MANTENIMIENTO = 'http://purl.org/adms/status/Withdrawn'
# Valor propio (no ADMS): sin fecha de modificación conocida o periodicidad
# desconocida. Es el valor inicial hasta que corre el cron.
STATUS_SIN_DETERMINAR = 'sin_determinar'


# ===========================================================================
# HELPERS
# ===========================================================================

def _parse_date(value):
    """Convierte string ISO o datetime a datetime. Retorna None si falla."""
    if not value:
        return None
    if isinstance(value, datetime.datetime):
        return value
    if isinstance(value, datetime.date):
        return datetime.datetime(value.year, value.month, value.day)
    try:
        # CKAN almacena fechas como strings ISO: "2024-03-15" o "2024-03-15T10:00:00"
        raw = str(value).strip()
        if 'T' in raw:
            return datetime.datetime.fromisoformat(raw)
        else:
            return datetime.datetime.strptime(raw, '%Y-%m-%d')
    except (TypeError, ValueError):
        return None


def _get_latest_modified(resources):
    """
    Recorre los recursos y retorna (latest_datetime, fuente) donde fuente es
    'dataset_type' si se encontró al menos un recurso de tipo Dataset,
    o 'fallback' si se usaron todos los recursos.

    Prioridad 1: recursos con distribution_type en DATASET_DISTRIBUTION_TYPES
    Prioridad 2: todos los recursos (fallback)

    Solo se usa last_modified del recurso (lo escribe el cron a partir del
    header Last-Modified, o CKAN al subir un archivo). No hay fallback a
    metadata_modified ni created: editar metadatos no implica datos nuevos.
    """
    def _best_date_for_resource(res):
        return _parse_date(res.get('last_modified'))

    # Intento 1: solo recursos de tipo Dataset
    dataset_resources = [
        r for r in resources
        if r.get('distribution_type') in DATASET_DISTRIBUTION_TYPES
    ]

    if dataset_resources:
        dates = [_best_date_for_resource(r) for r in dataset_resources]
        dates = [d for d in dates if d]
        if dates:
            return max(dates), 'dataset_type'

    # Fallback: todos los recursos
    if resources:
        dates = [_best_date_for_resource(r) for r in resources]
        dates = [d for d in dates if d]
        if dates:
            return max(dates), 'fallback'

    return None, None


def _compute_status(last_modified_dt, accrual_periodicity):
    """
    Retorna el valor de status según la periodicidad y la última modificación.
    El orden de los chequeos importa:

    1. periodicidad vacía o desconocida          → STATUS_SIN_DETERMINAR
    2. eventual (IRREG)                          → STATUS_VIGENTE (sin mirar fechas)
    3. sin last_modified                         → STATUS_SIN_DETERMINAR
    4. (hoy - last_modified) > tolerancia * 2    → STATUS_SIN_MANTENIMIENTO
    5. (hoy - last_modified) > tolerancia        → STATUS_DESACTUALIZADO
    6. si no                                     → STATUS_VIGENTE
    """
    if not accrual_periodicity or accrual_periodicity not in PERIOD_TOLERANCE:
        return STATUS_SIN_DETERMINAR

    tolerance = PERIOD_TOLERANCE[accrual_periodicity]

    # eventual → siempre vigente
    if tolerance is None:
        return STATUS_VIGENTE

    if not last_modified_dt:
        return STATUS_SIN_DETERMINAR

    # Comparamos en UTC naive: CKAN guarda last_modified en UTC sin tz, y si
    # viene con tz (p. ej. del header HTTP) se convierte antes de descartarla.
    today = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    if last_modified_dt.tzinfo is not None:
        last_modified_dt = last_modified_dt.astimezone(
            datetime.timezone.utc).replace(tzinfo=None)

    delta = today - last_modified_dt

    if delta > tolerance * 2:
        return STATUS_SIN_MANTENIMIENTO
    elif delta > tolerance:
        return STATUS_DESACTUALIZADO
    else:
        return STATUS_VIGENTE


def site_user_context(**extra):
    """
    Contexto para escrituras de sistema (CLI, tareas, hooks): ignore_auth más
    el site user de CKAN. El plugin activity necesita un usuario real en
    context['user'] para registrar la actividad; sin él falla con
    "User not found".
    """
    site_user = toolkit.get_action('get_site_user')({'ignore_auth': True}, {})
    context = {'ignore_auth': True, 'user': site_user['name']}
    context.update(extra)
    return context


def recalculate_dataset_fields(pkg_id):
    """
    Puede llamarse desde cualquier contexto: plugin, tarea asincrónica, CLI.
    Hace package_show, calcula y patchea si hay cambios.

    Los datasets en sin mantenimiento no se tocan: es una marca del nodo.
    Si no hay fecha, dataset_modified se deja como está.
    """
    pkg_dict = toolkit.get_action('package_show')(
        {'ignore_auth': True},
        {'id': pkg_id}
    )

    if pkg_dict.get('dataset_status') == STATUS_SIN_MANTENIMIENTO:
        return {}

    resources = pkg_dict.get('resources', [])
    latest_dt, fuente = _get_latest_modified(resources)
    dataset_modified = latest_dt.date().isoformat() if latest_dt else None
    accrual_periodicity = pkg_dict.get('dataset_accrualPeriodicity')
    new_status = _compute_status(latest_dt, accrual_periodicity)

    patch_data = {}
    if dataset_modified and dataset_modified != pkg_dict.get('dataset_modified'):
        patch_data['dataset_modified'] = dataset_modified
    if new_status and new_status != pkg_dict.get('dataset_status'):
        patch_data['dataset_status'] = new_status

    if patch_data:
        toolkit.get_action('package_patch')(
            site_user_context(__recalculating_dataset_fields=True),
            {'id': pkg_id, **patch_data}
        )
        log.info('Dataset %s actualizado: %s', pkg_id, patch_data)

    return patch_data