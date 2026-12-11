"""
Rutas del asistente de IA (protegidas con JWT).

    GET    /asistente/estado                  -> si está activo, uso y gasto
    POST   /asistente/mensajes                -> preguntar (respuesta en vivo, SSE)
    GET    /asistente/conversaciones          -> conversaciones del usuario
    GET    /asistente/conversaciones/{id}     -> una conversación completa
    DELETE /asistente/conversaciones/{id}
    POST   /asistente/acciones/{id}/confirmar -> ejecutar lo propuesto
    POST   /asistente/acciones/{id}/cancelar
"""

import json
from typing import Annotated, Iterator

from fastapi import APIRouter, Depends, status
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.dependencies.auth import CurrentUser, get_current_user
from app.schemas.asistente import (
    AccionResponse,
    ConversacionResponse,
    ConversacionResumen,
    EstadoAsistente,
    PreguntaAsistente,
)
from app.services.asistente_service import AsistenteService, accion_a_respuesta

router = APIRouter(
    prefix="/asistente", tags=["Asistente"], dependencies=[Depends(get_current_user)]
)

Db = Annotated[Session, Depends(get_db)]


@router.get("/estado", response_model=EstadoAsistente, summary="Uso y disponibilidad")
def estado(db: Db) -> EstadoAsistente:
    return AsistenteService(db).estado()


@router.post("/mensajes", summary="Preguntar al asistente (text/event-stream)")
def preguntar(data: PreguntaAsistente, db: Db, usuario: CurrentUser) -> StreamingResponse:
    conversacion_id = AsistenteService(db).iniciar(
        usuario.id, data.mensaje, data.conversacion_id
    )

    def eventos() -> Iterator[str]:
        for evento in AsistenteService.responder(conversacion_id):
            yield f"data: {json.dumps(evento, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        eventos(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/conversaciones", response_model=list[ConversacionResumen])
def conversaciones(db: Db, usuario: CurrentUser) -> list[ConversacionResumen]:
    return [
        ConversacionResumen(id=c.id, titulo=c.titulo, actualizada_at=c.actualizada_at)
        for c in AsistenteService(db).listar(usuario.id)
    ]


@router.get("/conversaciones/{conversacion_id}", response_model=ConversacionResponse)
def conversacion(conversacion_id: int, db: Db, usuario: CurrentUser) -> ConversacionResponse:
    return AsistenteService(db).ver(conversacion_id, usuario.id)


@router.delete("/conversaciones/{conversacion_id}", status_code=status.HTTP_204_NO_CONTENT)
def eliminar(conversacion_id: int, db: Db, usuario: CurrentUser) -> None:
    AsistenteService(db).eliminar(conversacion_id, usuario.id)


@router.post("/acciones/{accion_id}/confirmar", response_model=AccionResponse)
def confirmar(accion_id: int, db: Db, usuario: CurrentUser) -> AccionResponse:
    """Ejecuta la acción. Si ya no es posible, vuelve con estado `fallida` y el motivo."""
    return accion_a_respuesta(AsistenteService(db).confirmar(accion_id, usuario.id))


@router.post("/acciones/{accion_id}/cancelar", response_model=AccionResponse)
def cancelar(accion_id: int, db: Db, usuario: CurrentUser) -> AccionResponse:
    return accion_a_respuesta(AsistenteService(db).cancelar(accion_id, usuario.id))
