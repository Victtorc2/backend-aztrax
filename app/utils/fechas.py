"""
Fechas del negocio: se GUARDA en UTC (sin zona) y se MUESTRA en hora de Perú.

Única fuente de verdad para convertir entre ambas. Perú no tiene horario de
verano, así que un desfase fijo de -5 horas es exacto y evita depender de la
base de zonas horarias del servidor.
"""

from datetime import date, datetime, time, timedelta, timezone
from typing import Annotated, Optional

from pydantic import AfterValidator

LIMA = timezone(timedelta(hours=-5))


def ahora_utc() -> datetime:
    """Momento actual en UTC, sin zona (formato de las columnas de la BD)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def hoy_lima() -> date:
    """Día actual en Perú."""
    return datetime.now(LIMA).date()


def a_lima(momento: datetime) -> datetime:
    """Convierte un momento guardado en UTC a hora de Perú."""
    if momento.tzinfo is None:
        momento = momento.replace(tzinfo=timezone.utc)
    return momento.astimezone(LIMA)


def a_utc(momento: datetime) -> datetime:
    """Convierte un momento con zona a UTC sin zona; sin zona, ya es UTC."""
    if momento.tzinfo is None:
        return momento
    return momento.astimezone(timezone.utc).replace(tzinfo=None)


def inicio_dia_utc(dia: date) -> datetime:
    """Instante UTC en que empieza `dia` en Perú (las 05:00 UTC)."""
    return a_utc(datetime.combine(dia, time.min, tzinfo=LIMA))


def fin_dia_utc(dia: date) -> datetime:
    """Instante UTC en que termina `dia` en Perú (límite EXCLUSIVO)."""
    return inicio_dia_utc(dia) + timedelta(days=1)


def filtro_dias(columna, desde: Optional[date], hasta: Optional[date]) -> list:
    """Condiciones SQL para [desde, hasta], ambos días de Perú inclusive."""
    condiciones = []
    if desde is not None:
        condiciones.append(columna >= inicio_dia_utc(desde))
    if hasta is not None:
        condiciones.append(columna < fin_dia_utc(hasta))
    return condiciones


# Tipo para las respuestas: sale como "2026-09-30T21:30:00-05:00", de modo que
# el navegador muestra el día y la hora correctos.
FechaPeru = Annotated[datetime, AfterValidator(a_lima)]
