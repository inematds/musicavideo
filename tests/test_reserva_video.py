"""A reserva do clipe só entra se INEMA_VIDEO_RESERVA disser (Nei, 22/12/2026)."""
import subprocess

import pytest

from providers.agnes import concat_ffmpeg
from providers.base import ProviderError, Resultado
from src import executor


class Falso:
    def __init__(self, falha=None, ok=True):
        self.falha, self.ok, self.pedidos = falha, ok, []

    def disponivel(self):
        return self.ok, "" if self.ok else "sem login"

    def gerar(self, modelo, params, w):
        self.pedidos.append((modelo, params))
        if self.falha:
            raise ProviderError(self.falha)
        return Resultado(w / "clipe.mp4", 0.0, {"shots": 2})


def _roda(plano_ok, tmp_path, monkeypatch, reserva, a, k):
    monkeypatch.setenv("INEMA_VIDEO_RESERVA", reserva)
    plano_ok["clipe"]["motor"] = "agnes:v"
    reg = {"agnes:v": {"provider": a, "modelo": {"id": "v"}}, "kling:k": {"provider": k, "modelo": {"id": "k"}}}
    res = executor._reserva_do_clipe("clipe", plano_ok, reg)
    return executor._gerar("clipe", plano_ok, a, {"id": "v"}, {"decupagem": []}, tmp_path, reg, res, "" if a.ok else "sem login")


def test_principal_fora_do_ar_usa_a_reserva(plano_ok, tmp_path, monkeypatch):
    a, k = Falso(ok=False), Falso()
    assert _roda(plano_ok, tmp_path, monkeypatch, "kling:k", a, k).meta["falha_principal"] == "sem login"
    assert a.pedidos == []


@pytest.mark.parametrize("erro,usa", [("kling: tempo esgotado (30 min) no shot 1", False), ("kling: CLI travou (>900s)", False),
                                      ("kling recusou: x", True), ("kling: shot 1 falhou: {}", True)])
def test_kling_para_kling_so_com_falha_confirmada(plano_ok, tmp_path, erro, usa):
    a, b = Falso(erro), Falso()
    plano_ok["clipe"]["motor"] = "kling:a"
    reg = {"kling:b": {"provider": b, "modelo": {"id": "b"}}}
    if usa:
        executor._gerar("clipe", plano_ok, a, {"id": "a"}, {"decupagem": []}, tmp_path, reg, "kling:b")
    else:
        with pytest.raises(ProviderError, match="duas vezes"):
            executor._gerar("clipe", plano_ok, a, {"id": "a"}, {"decupagem": []}, tmp_path, reg, "kling:b")
    assert len(b.pedidos) == int(usa)


def test_a_reserva_mantem_o_tempo_de_cada_shot():
    dec = [{"n": n, "duracao_s": d} for n, d in ((1, 3), (2, 6.5), (3, 14))]
    k = executor._params_reserva("kling:kling-v2_6", {"decupagem": dec})["decupagem"]
    assert k == dec
    a = executor._params_reserva("agnes:agnes-video-2.5-flash", {"decupagem": dec})["decupagem"]
    assert [(s["duracao_s"], s["duracao_final_s"]) for s in a] == [(4, 3), (7, 6.5), (12, 14)]


@pytest.mark.parametrize("alvo", [3, 3.8])
def test_agnes_corta_no_tempo_do_plano(tmp_path, monkeypatch, alvo):
    from providers import agnes
    from src.recorte import duracao
    (tmp_path / "raw").mkdir()

    def baixa(url, alvo):
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc=s=320x180:r=24:d=4", "-pix_fmt", "yuv420p", str(alvo)], check=True)
        return alvo
    monkeypatch.setattr(agnes, "baixar", baixa)
    monkeypatch.setattr(agnes, "http_json", lambda url, metodo="GET", *a, **k: {"id": "1"} if metodo == "POST" else {"status": "completed", "url": "u"})
    monkeypatch.setattr(agnes, "url_do_video", lambda st: "u")
    monkeypatch.setattr(agnes.Agnes, "_headers", lambda self: {})
    arq = agnes.Agnes({"modelos": []})._um_shot("a door", {"n": 1, "duracao_s": 4, "duracao_final_s": alvo}, "1312", "736", tmp_path)
    assert abs(duracao(arq) - alvo) < 0.05


def test_kling_nao_repaga_download_quebrado(tmp_path, monkeypatch):
    from providers import kling
    pedidos = []

    def shot(self, modelo, s, params, w):
        pedidos.append(s["prompt"])
        raise ProviderError("download falhou em https://x: timeout")
    monkeypatch.setattr(kling.Kling, "_um_shot", shot)
    with pytest.raises(ProviderError):
        kling.Kling({"modelos": []}).gerar("m", {"decupagem": [{"n": 1, "prompt": "a", "prompt_alt": "b"}]}, tmp_path)
    assert pedidos == ["a"]


def test_variavel_repetida_vale_a_ultima(tmp_path, monkeypatch):
    from src.planner import reserva_video
    arq = tmp_path / "m.env"; arq.write_text("INEMA_VIDEO_RESERVA=kling:k\nINEMA_VIDEO_RESERVA=\n")
    monkeypatch.setenv("INEMA_MODELOS_ENV", str(arq)); monkeypatch.delenv("INEMA_VIDEO_RESERVA", raising=False)
    assert reserva_video() is None


def test_sem_reserva_a_falha_sobe(plano_ok, tmp_path, monkeypatch):
    a, k = Falso("503"), Falso()
    with pytest.raises(ProviderError, match="503"):
        _roda(plano_ok, tmp_path, monkeypatch, "", a, k)
    assert k.pedidos == [] and "tem_reserva" not in a.pedidos[0][1]


def test_reserva_definida_assume_e_fica_registrada(plano_ok, tmp_path, monkeypatch):
    a, k = Falso("429 daily"), Falso()
    r = _roda(plano_ok, tmp_path, monkeypatch, "kling:k", a, k)
    assert a.pedidos[0][1]["tem_reserva"] and k.pedidos[0][0] == "k"
    assert r.meta["motor_reserva"] == "kling:k" and "429" in r.meta["falha_principal"]
    assert plano_ok["clipe"]["motor"] == "agnes:v"          # o plano não muda


def test_principal_ok_nao_toca_na_reserva(plano_ok, tmp_path, monkeypatch):
    a, k = Falso(), Falso()
    assert "motor_reserva" not in _roda(plano_ok, tmp_path, monkeypatch, "kling:k", a, k).meta
    assert k.pedidos == []


def test_reserva_fora_do_ar_para(plano_ok, tmp_path, monkeypatch):
    a, k = Falso("503"), Falso(ok=False)
    with pytest.raises(ProviderError):
        _roda(plano_ok, tmp_path, monkeypatch, "kling:k", a, k)
    assert k.pedidos == []


def test_shots_de_dois_motores_viram_um_formato(tmp_path):
    (tmp_path / "raw").mkdir()
    shots = []
    for n, (tam, fps) in enumerate((("1312x736", 24), ("1280x720", 30))):
        s = tmp_path / "raw" / f"shot-{n}.mp4"
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"testsrc=s={tam}:r={fps}:d=1", "-pix_fmt", "yuv420p", str(s)], check=True)
        shots.append(s)
    alvo = concat_ffmpeg(shots, tmp_path / "clipe.mp4")
    out = subprocess.run(["ffprobe", "-v", "error", "-count_frames", "-select_streams", "v:0", "-show_entries",
                          "stream=width,height,nb_read_frames", "-of", "csv=p=0", str(alvo)], capture_output=True, text=True).stdout
    assert out.strip().split(",") == ["1312", "736", "48"]
