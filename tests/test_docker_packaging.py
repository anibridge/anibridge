"""Regression contracts for Docker packaging and container init."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_dockerfile_uses_cached_deps_and_selective_runtime_copy() -> None:
    """Builder should cache deps and the final image should not COPY the whole tree."""
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")

    assert "apk add --no-cache git" not in dockerfile
    assert "COPY . /app" not in dockerfile
    assert "uv sync --frozen --no-dev --no-install-project" in dockerfile
    assert "COPY ./main.py ./pyproject.toml ./alembic.ini /app/" in dockerfile
    assert "COPY ./src /app/src" in dockerfile
    assert "COPY ./alembic /app/alembic" in dockerfile
    assert "COPY --from=node-builder /app/build /app/frontend/build" in dockerfile


def test_docker_init_chowns_config_not_app() -> None:
    """Init must not recursively chown /app on every container start."""
    init_script = (ROOT / "scripts" / "docker_init.sh").read_text(encoding="utf-8")

    assert 'chown -R "$PUID:$PGID" /app' not in init_script
    assert 'chown -R "$PUID:$PGID" /config' in init_script
