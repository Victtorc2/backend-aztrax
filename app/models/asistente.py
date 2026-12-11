"""
Modelos ORM del asistente de IA.

- `asistente_conversaciones` / `asistente_mensajes`: el chat tal como se envía a
  la API. Los mensajes solo se AGREGAN: editar el historial invalida la memoria
  de razonamiento y la caché del modelo.
- `asistente_acciones`: lo que el asistente propone hacer. Nada se ejecuta hasta
  que el usuario lo confirma.
- `asistente_uso`: preguntas y costo por día.
"""

import json
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy import (
    JSON, Boolean, Date, DateTime, ForeignKey, Integer, Numeric, String, Text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.types import TypeDecorator

from app.db.base import Base
from app.utils.fechas import ahora_utc


class JsonExacto(TypeDecorator):
    """
    JSON guardado como texto. El tipo JSON de MySQL reordena las claves, y la API
    exige que cada mensaje vuelva exactamente como salió.
    """

    impl = Text(length=16_777_215)  # MEDIUMTEXT en MySQL
    cache_ok = True

    def process_bind_param(self, value, dialect):
        return json.dumps(value)

    def process_result_value(self, value, dialect):
        return json.loads(value)


class AsistenteConversacion(Base):
    __tablename__ = "asistente_conversaciones"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    usuario_id: Mapped[int] = mapped_column(
        ForeignKey("usuarios.id"), index=True, nullable=False
    )
    titulo: Mapped[str] = mapped_column(String(80), nullable=False)
    # Tamaño del último envío, para no dejar crecer el chat sin límite.
    tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # Mientras responde, impide que otro envío mezcle el historial.
    ocupada_hasta: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    actualizada_at: Mapped[datetime] = mapped_column(
        DateTime, default=ahora_utc, nullable=False
    )

    mensajes: Mapped[list["AsistenteMensaje"]] = relationship(
        order_by="AsistenteMensaje.id", cascade="all, delete-orphan"
    )
    acciones: Mapped[list["AsistenteAccion"]] = relationship(
        order_by="AsistenteAccion.id", cascade="all, delete-orphan"
    )


class AsistenteMensaje(Base):
    __tablename__ = "asistente_mensajes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    conversacion_id: Mapped[int] = mapped_column(
        ForeignKey("asistente_conversaciones.id"), index=True, nullable=False
    )
    rol: Mapped[str] = mapped_column(String(10), nullable=False)
    contenido: Mapped[list[dict[str, Any]]] = mapped_column(JsonExacto, nullable=False)


class AsistenteAccion(Base):
    __tablename__ = "asistente_acciones"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    conversacion_id: Mapped[int] = mapped_column(
        ForeignKey("asistente_conversaciones.id"), index=True, nullable=False
    )
    # Llamada del modelo que la propuso: ubica la tarjeta dentro del chat.
    tool_use_id: Mapped[str] = mapped_column(String(80), nullable=False)
    tipo: Mapped[str] = mapped_column(String(20), nullable=False)
    datos: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    tarjeta: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    # pendiente, ejecutada, cancelada, fallida
    estado: Mapped[str] = mapped_column(String(12), default="pendiente", nullable=False)
    resultado: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON, nullable=True)
    # True cuando el modelo ya sabe en qué terminó.
    avisada: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    creada_at: Mapped[datetime] = mapped_column(DateTime, default=ahora_utc, nullable=False)


class AsistenteUso(Base):
    __tablename__ = "asistente_uso"

    dia: Mapped[date] = mapped_column(Date, primary_key=True)  # día de Perú
    preguntas: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    costo_usd: Mapped[Decimal] = mapped_column(Numeric(12, 6), default=0, nullable=False)
