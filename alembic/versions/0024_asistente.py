"""asistente de IA: conversaciones, mensajes, acciones y uso diario

Revision ID: 0024_asistente
Revises: 0023_stock_y_entrega
Create Date: 2026-12-11 12:00:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0024_asistente"
down_revision: Union[str, None] = "0023_stock_y_entrega"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "asistente_conversaciones",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("usuario_id", sa.Integer(), sa.ForeignKey("usuarios.id"), nullable=False),
        sa.Column("titulo", sa.String(length=80), nullable=False),
        sa.Column("tokens", sa.Integer(), nullable=False),
        sa.Column("ocupada_hasta", sa.DateTime(), nullable=True),
        sa.Column("actualizada_at", sa.DateTime(), nullable=False),
    )
    op.create_index(
        op.f("ix_asistente_conversaciones_usuario_id"),
        "asistente_conversaciones", ["usuario_id"],
    )
    op.create_table(
        "asistente_mensajes",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "conversacion_id", sa.Integer(),
            sa.ForeignKey("asistente_conversaciones.id"), nullable=False,
        ),
        sa.Column("rol", sa.String(length=10), nullable=False),
        # MEDIUMTEXT: el tipo JSON de MySQL reordena las claves.
        sa.Column("contenido", sa.Text(length=16_777_215), nullable=False),
    )
    op.create_index(
        op.f("ix_asistente_mensajes_conversacion_id"),
        "asistente_mensajes", ["conversacion_id"],
    )
    op.create_table(
        "asistente_acciones",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "conversacion_id", sa.Integer(),
            sa.ForeignKey("asistente_conversaciones.id"), nullable=False,
        ),
        sa.Column("tool_use_id", sa.String(length=80), nullable=False),
        sa.Column("tipo", sa.String(length=20), nullable=False),
        sa.Column("datos", sa.JSON(), nullable=False),
        sa.Column("tarjeta", sa.JSON(), nullable=False),
        sa.Column("estado", sa.String(length=12), nullable=False),
        sa.Column("resultado", sa.JSON(), nullable=True),
        sa.Column("avisada", sa.Boolean(), nullable=False),
        sa.Column("creada_at", sa.DateTime(), nullable=False),
    )
    op.create_index(
        op.f("ix_asistente_acciones_conversacion_id"),
        "asistente_acciones", ["conversacion_id"],
    )
    op.create_table(
        "asistente_uso",
        sa.Column("dia", sa.Date(), primary_key=True),
        sa.Column("preguntas", sa.Integer(), nullable=False),
        sa.Column("costo_usd", sa.Numeric(12, 6), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("asistente_uso")
    op.drop_table("asistente_acciones")
    op.drop_table("asistente_mensajes")
    op.drop_table("asistente_conversaciones")
