"""O motor de vídeo do clipe vem de INEMA_VIDEO_MOTOR/MODELO (Nei, 22/12/2026)."""
from src import planner


def _env(tmp_path, monkeypatch, texto):
    for k in ("INEMA_VIDEO_MOTOR", "INEMA_VIDEO_MODELO"):
        monkeypatch.delenv(k, raising=False)
    arq = tmp_path / "modelos.env"
    arq.write_text(texto)
    monkeypatch.setenv("INEMA_MODELOS_ENV", str(arq))
    return planner._motor_video()


def test_variavel_manda(tmp_path, monkeypatch):
    assert _env(tmp_path, monkeypatch, "INEMA_VIDEO_MOTOR=kling\nINEMA_VIDEO_MODELO=kling-v2_6\n") == "kling:kling-v2_6"


def test_sem_variavel_ou_pela_metade_vale_o_padrao(tmp_path, monkeypatch):
    assert _env(tmp_path, monkeypatch, "X=1\n") == planner.MOTORES_DEFAULT["clipe"]
    assert _env(tmp_path, monkeypatch, "INEMA_VIDEO_MOTOR=kling\nINEMA_VIDEO_MODELO=\n") == planner.MOTORES_DEFAULT["clipe"]
