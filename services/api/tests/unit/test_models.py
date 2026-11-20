from sqlalchemy import Column, Integer, String, Table

from app.models import Base


def test_constraint_names_follow_naming_convention():
    table = Table(
        "widgets_test",
        Base.metadata,
        Column("id", Integer, primary_key=True),
        Column("code", String, unique=True),
    )
    try:
        assert table.primary_key.name == "pk_widgets_test"
        names = {c.name for c in table.constraints}
        assert "uq_widgets_test_code" in names
    finally:
        Base.metadata.remove(table)
