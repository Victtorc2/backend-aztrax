"""Schemas del asistente de IA."""

from decimal import Decimal
from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator

from app.utils.fechas import FechaPeru


class PreguntaAsistente(BaseModel):
    mensaje: str = Field(..., min_length=1, max_length=4000)
    conversacion_id: Optional[int] = Field(default=None, gt=0)

    @field_validator("mensaje")
    @classmethod
    def _con_texto(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("Escribe un mensaje")
        return v.strip()


class EstadoAsistente(BaseModel):
    activo: bool                # False si falta la clave de la API
    preguntas_hoy: int
    limite_diario: int
    gasto_mes_soles: Decimal    # aproximado


class LineaTarjeta(BaseModel):
    texto: str
    detalle: str
    monto: str


class DatoTarjeta(BaseModel):
    etiqueta: str
    valor: str


class Tarjeta(BaseModel):
    titulo: str
    boton: str
    lineas: list[LineaTarjeta]
    datos: list[DatoTarjeta]
    total: Optional[str]
    aviso: Optional[str]
    peligro: bool


class Enlace(BaseModel):
    texto: str
    ruta: str


class ResultadoAccion(BaseModel):
    texto: str
    enlace: Optional[Enlace] = None


class AccionResponse(BaseModel):
    id: int
    estado: Literal["pendiente", "ejecutada", "cancelada", "fallida"]
    tarjeta: Tarjeta
    resultado: Optional[ResultadoAccion] = None


class ParteMensaje(BaseModel):
    """Un trozo de la conversación, en el orden en que ocurrió."""

    tipo: Literal["texto", "paso", "accion"]
    texto: Optional[str] = None
    accion: Optional[AccionResponse] = None


class MensajeResponse(BaseModel):
    rol: Literal["usuario", "asistente"]
    partes: list[ParteMensaje]


class ConversacionResumen(BaseModel):
    id: int
    titulo: str
    actualizada_at: FechaPeru


class ConversacionResponse(ConversacionResumen):
    mensajes: list[MensajeResponse]
