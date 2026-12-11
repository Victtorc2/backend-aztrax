"""
Rutas de rotación de productos (protegidas con JWT):
    GET /rotacion             -> qué se vende más rápido, tendencia y stock
    GET /rotacion/sugerencias -> qué pedir, cuánto y con qué urgencia
    GET /rotacion/combos      -> qué productos ofrecer juntos y a qué precio
"""

from datetime import date, timedelta
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.dependencies.auth import get_current_user
from app.schemas.combos import SugerenciasCombos
from app.schemas.rotacion import (
    Agrupar,
    FiltroRotacion,
    OrdenRotacion,
    ReporteRotacion,
    SugerenciaCompra,
)
from app.services.combos_service import CombosService
from app.services.rotacion_service import RotacionService
from app.utils.fechas import hoy_lima

router = APIRouter(
    prefix="/rotacion",
    tags=["Rotación"],
    dependencies=[Depends(get_current_user)],
)


@router.get("", response_model=ReporteRotacion, summary="Velocidad de venta por producto")
def obtener_rotacion(
    db: Annotated[Session, Depends(get_db)],
    dias: Annotated[int, Query(ge=1, le=366, description="Últimos N días, incluido hoy")] = 30,
    desde: Annotated[
        Optional[date], Query(ge=date(2000, 1, 1), description="Reemplaza a `dias`")
    ] = None,
    hasta: Annotated[Optional[date], Query(ge=date(2000, 1, 1))] = None,
    agrupar: Agrupar = Agrupar.PRODUCTO,
    filtro: Optional[FiltroRotacion] = None,
    orden: OrdenRotacion = OrdenRotacion.VELOCIDAD,
    q: Annotated[str, Query(max_length=150)] = "",
    categoria: Optional[int] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
) -> ReporteRotacion:
    """Excluye ventas anuladas y productos inactivos. Días en hora de Perú."""
    hasta = min(hasta or hoy_lima(), hoy_lima())
    desde = desde or hasta - timedelta(days=dias - 1)
    return RotacionService(db).reporte(
        desde=desde,
        hasta=hasta,
        agrupar=agrupar,
        filtro=filtro,
        orden=orden,
        q=q,
        categoria=categoria,
        page=page,
        page_size=page_size,
    )


@router.get(
    "/sugerencias", response_model=list[SugerenciaCompra], summary="Qué pedir y cuánto"
)
def obtener_sugerencias(
    db: Annotated[Session, Depends(get_db)],
    cobertura: Annotated[
        int, Query(ge=7, le=180, description="Días de venta que debe cubrir la compra")
    ] = 30,
) -> list[SugerenciaCompra]:
    """Ordenado por urgencia y, dentro de ella, por velocidad de venta."""
    return RotacionService(db).sugerencias(cobertura=cobertura)


@router.get("/combos", response_model=SugerenciasCombos, summary="Combos sugeridos")
def obtener_combos(
    db: Annotated[Session, Depends(get_db)],
    descuento: Annotated[
        int, Query(ge=5, le=50, description="% de rebaja sobre el producto parado")
    ] = 20,
) -> SugerenciasCombos:
    """Junta lo que no sale con lo que sí, sin vender nunca por debajo del costo."""
    return CombosService(db).sugerir(descuento)
