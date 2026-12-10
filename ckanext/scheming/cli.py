# -*- coding: utf-8 -*-
"""
Comandos CLI del plugin dgobar_data_lifecycle.

    ckan -c /srv/app/ckan.ini dgobar-lifecycle refresh [--dataset ID] [--org NOMBRE] [--no-check-urls]

Pensado para correr una vez por día desde cron (ckan/cron_ckan, contenedor
ckan-worker), temprano a la mañana.
"""
import datetime
import ipaddress
import logging
import socket
from email.utils import parsedate_to_datetime
from urllib.parse import urlparse

import click
import requests

import ckan.model as model
from ckan.plugins import toolkit

from .utils import (
    STATUS_SIN_MANTENIMIENTO,
    _parse_date,
    recalculate_dataset_fields,
    site_user_context,
)

log = logging.getLogger(__name__)

HTTP_TIMEOUT = 10
HTTP_HEADERS = {"User-Agent": "ckan-dgobar-lifecycle/1.0"}


# ===========================================================================
# Consulta de Last-Modified
# ===========================================================================

def _is_public_url(url):
    """
    Solo http(s) y hosts que resuelven a IPs públicas. Evita que el servidor
    haga requests a la red interna (Docker, loopback, metadata de la nube).
    """
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    try:
        infos = socket.getaddrinfo(parsed.hostname, parsed.port or None)
    except (socket.gaierror, UnicodeError):
        return False
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0].split("%")[0])
        except ValueError:
            return False
        if not ip.is_global:
            return False
    return True


def _probe_url(url):
    """
    URL a consultar para obtener Last-Modified. Los links compartidos de
    SharePoint/OneDrive abren el visor web (HTML, sin Last-Modified); con
    download=1 sirven el archivo con su fecha real. No modifica el recurso.
    """
    try:
        parsed = urlparse(url)
    except ValueError:
        return url
    host = (parsed.hostname or "").lower()
    if host.endswith(".sharepoint.com") and "download=1" not in parsed.query:
        sep = "&" if parsed.query else "?"
        return url + sep + "download=1"
    return url


def _fetch_last_modified(url):
    """
    Retorna el header Last-Modified de la URL como datetime UTC naive, o None.
    Prueba HEAD y, si el servidor no lo soporta, GET sin descargar el cuerpo.
    """
    url = _probe_url(url)
    try:
        resp = requests.head(url, timeout=HTTP_TIMEOUT, allow_redirects=True,
                             headers=HTTP_HEADERS)
        if resp.status_code in (403, 405, 501):
            resp = requests.get(url, timeout=HTTP_TIMEOUT, allow_redirects=True,
                                headers=HTTP_HEADERS, stream=True)
            resp.close()
        if resp.status_code >= 400:
            return None
        header = resp.headers.get("Last-Modified")
        if not header:
            return None
        dt = parsedate_to_datetime(header)
    except (requests.RequestException, TypeError, ValueError):
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(datetime.timezone.utc).replace(tzinfo=None)
    return dt


def _refresh_resource_dates(pkg_dict):
    """
    Actualiza last_modified de los recursos con URL externa pública cuando el
    servidor informa una fecha distinta. Nunca borra un valor existente.
    Retorna la cantidad de recursos actualizados.
    """
    updated = 0
    for res in pkg_dict.get("resources", []):
        # Los uploads ya tienen last_modified exacto (lo setea CKAN al subir)
        if res.get("url_type") == "upload":
            continue
        url = (res.get("url") or "").strip()
        if not url or not _is_public_url(url):
            continue

        new_dt = _fetch_last_modified(url)
        if not new_dt:
            continue
        current_dt = _parse_date(res.get("last_modified"))
        if current_dt and current_dt.tzinfo is not None:
            current_dt = current_dt.astimezone(datetime.timezone.utc).replace(tzinfo=None)
        if current_dt == new_dt:
            continue

        toolkit.get_action("resource_patch")(
            site_user_context(__recalculating_dataset_fields=True),
            {"id": res["id"], "last_modified": new_dt.isoformat()},
        )
        updated += 1
    return updated


# ===========================================================================
# Selección de datasets
# ===========================================================================

def _dataset_ids(dataset, org):
    if dataset:
        pkg = model.Package.get(dataset)
        if not pkg:
            raise click.ClickException("No existe el dataset %s" % dataset)
        return [pkg.id]

    q = model.Session.query(model.Package.id).filter(
        model.Package.state == "active",
        model.Package.type == "dataset",
    )
    if org:
        group = model.Group.get(org)
        if not group or not group.is_organization:
            raise click.ClickException("No existe la organización %s" % org)
        q = q.filter(model.Package.owner_org == group.id)
    return [row[0] for row in q.order_by(model.Package.name).all()]


# ===========================================================================
# Comandos
# ===========================================================================

HELP_SETTINGS = {"help_option_names": ["-h", "--help"]}


@click.group(
    "dgobar-lifecycle",
    context_settings=HELP_SETTINGS,
    short_help="Ciclo de vida de datasets (dataset_modified / dataset_status).",
)
def lifecycle():
    """Ciclo de vida de los datasets de datos.gob.ar.

    Calcula dataset_modified y dataset_status a partir de la fecha de
    modificación de los recursos y de dataset_accrualPeriodicity. Es el único
    lugar donde se calculan: los harvesters ignoran esos campos.

    \b
    Status posibles:
      actualizado         dentro de la tolerancia de la periodicidad
                          (o periodicidad eventual)
      desactualizado      pasó más que la tolerancia
      sin mantenimiento   pasó más del doble de la tolerancia, o lo marcó
                          el nodo (estos datasets no se vuelven a revisar)
      sin determinar      sin fecha conocida o sin periodicidad
    """


@lifecycle.command(
    context_settings=HELP_SETTINGS,
    short_help="Actualiza fechas de recursos y recalcula modified/status.",
)
@click.option("--dataset", metavar="ID_O_NAME",
              help="Procesa un único dataset (id o name).")
@click.option("--org", metavar="ID_O_NAME",
              help="Procesa solo los datasets de una organización (id o name).")
@click.option("--check-urls/--no-check-urls", default=True, show_default=True,
              help="Consultar el header Last-Modified de las URLs de los "
                   "recursos. Con --no-check-urls solo recalcula con las "
                   "fechas ya guardadas.")
def refresh(dataset, org, check_urls):
    """Actualiza last_modified de los recursos y recalcula dataset_modified
    y dataset_status.

    Sin --dataset ni --org procesa todos los datasets activos. Saltea los
    que están en "sin mantenimiento". Los recursos subidos (upload) y las URLs
    que no son públicas (red interna, localhost) no se consultan.

    \b
    Ejemplos:
      ckan -c /srv/app/ckan.ini dgobar-lifecycle refresh
      ckan -c /srv/app/ckan.ini dgobar-lifecycle refresh --dataset mi-dataset
      ckan -c /srv/app/ckan.ini dgobar-lifecycle refresh --org mi-org --no-check-urls
    """
    ids = _dataset_ids(dataset, org)
    stats = {"total": len(ids), "sin_mantenimiento": 0, "recursos": 0,
             "actualizados": 0, "errores": 0}
    click.echo("dgobar-lifecycle refresh: %d datasets (check-urls=%s)"
               % (len(ids), check_urls))

    for pkg_id in ids:
        try:
            pkg_dict = toolkit.get_action("package_show")(
                {"ignore_auth": True, "use_cache": False}, {"id": pkg_id}
            )
            if pkg_dict.get("dataset_status") == STATUS_SIN_MANTENIMIENTO:
                stats["sin_mantenimiento"] += 1
                continue

            if check_urls:
                stats["recursos"] += _refresh_resource_dates(pkg_dict)

            if recalculate_dataset_fields(pkg_id):
                stats["actualizados"] += 1
        except Exception:
            stats["errores"] += 1
            log.exception("dgobar-lifecycle: error procesando %s", pkg_id)
        finally:
            # libera la sesión entre datasets para no acumular objetos
            model.Session.remove()

    click.echo(
        "Listo. datasets=%(total)d, salteados sin mantenimiento=%(sin_mantenimiento)d, "
        "recursos con fecha nueva=%(recursos)d, datasets actualizados=%(actualizados)d, "
        "errores=%(errores)d" % stats
    )
