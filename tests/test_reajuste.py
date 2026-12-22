"""A faixa real quase nunca tem a duração que o plano chutou."""
import json
import pytest
from pathlib import Path

from src.planner import reajustar_decupagem, precisa_reajuste


def _decup(n, dur=5):
    return [{"n": i, "secao": "refrão", "duracao_s": dur, "camera": "c",
             "descricao": f"d{i}", "prompt": f"shot {i}"} for i in range(1, n + 1)]


def test_diferenca_pequena_nao_mexe(plano_ok):
    plano_ok["clipe"]["decupagem"] = _decup(36)      # 180s
    assert precisa_reajuste(plano_ok, 182.0) is False   # 2s: dentro de um shot


def test_faixa_bem_mais_longa_pede_reajuste(plano_ok):
    plano_ok["clipe"]["decupagem"] = _decup(36)      # 180s
    assert precisa_reajuste(plano_ok, 210.0) is True


def test_faixa_mais_curta_tambem_pede(plano_ok):
    plano_ok["clipe"]["decupagem"] = _decup(36)
    assert precisa_reajuste(plano_ok, 150.0) is True


def test_reajuste_pede_a_duracao_certa_ao_planejador(outdir, plano_ok):
    plano_ok["clipe"]["decupagem"] = _decup(36)
    w = outdir / "s"
    w.mkdir(parents=True)
    (w / "plano.json").write_text(json.dumps(plano_ok), encoding="utf-8")
    visto = {}

    def fake_llm(prompt):
        visto["prompt"] = prompt
        novo = dict(plano_ok["clipe"], decupagem=_decup(42))     # 210s
        return json.dumps(novo)

    plano = reajustar_decupagem(w, 210.0, chamar_llm=fake_llm)
    assert "210" in visto["prompt"]                    # disse a duração real
    assert len(plano["clipe"]["decupagem"]) == 42
    gravado = json.loads((w / "plano.json").read_text(encoding="utf-8"))
    assert len(gravado["clipe"]["decupagem"]) == 42    # persistiu


def test_reajuste_recusa_decupagem_que_nao_cobre(outdir, plano_ok):
    plano_ok["clipe"]["decupagem"] = _decup(36)
    w = outdir / "s2"
    w.mkdir(parents=True)
    (w / "plano.json").write_text(json.dumps(plano_ok), encoding="utf-8")

    def llm_teimoso(prompt):
        return json.dumps(dict(plano_ok["clipe"], decupagem=_decup(10)))   # 50s

    with pytest.raises(ValueError, match="cobre"):
        reajustar_decupagem(w, 210.0, chamar_llm=llm_teimoso)


def test_retimar_respeita_piso_teto_e_fecha_no_alvo():
    from src.planner import retimar_decupagem_para
    d = [{"n": i, "duracao_s": v} for i, v in enumerate([7, 5, 3, 3, 4, 6, 12, 20], 1)]
    r = retimar_decupagem_para(d, 60, minimo=4, maximo=12)
    durs = [s["duracao_s"] for s in r]
    assert sum(durs) == 60
    assert all(4 <= x <= 12 for x in durs)
    assert all(isinstance(x, int) for x in durs)
    # os mais longos batem no teto, os mais curtos no piso
    assert durs[7] == 12 and durs[6] == 12
    assert durs[2] == durs[3] == 4


def test_retimar_nao_inventa_shot_nem_perde_campo():
    from src.planner import retimar_decupagem_para
    d = [{"n": 1, "duracao_s": 3, "prompt": "p", "secao": "intro"}]
    r = retimar_decupagem_para(d, 4)
    assert len(r) == 1 and r[0]["prompt"] == "p" and r[0]["duracao_s"] == 4


def test_params_do_clipe_25_reescala_para_4_12_sem_mudar_a_soma(monkeypatch):
    """2026-10-13: agnes-video-v2.0 saiu da API; o 2.5-flash só aceita 4..12 s."""
    import src.executor as ex
    import src.planner as pl
    monkeypatch.setattr(pl, "reescritor_de_prompt", lambda: None)
    decup = [{"n": i, "duracao_s": v, "prompt": "p"} for i, v in enumerate([3, 3, 3, 15, 6], 1)]
    plano = {"clipe": {"motor": "agnes:agnes-video-2.5-flash", "decupagem": decup}}
    durs = [s["duracao_s"] for s in ex._params_de(plano, "clipe")["decupagem"]]
    assert sum(durs) == 30 and all(4 <= x <= 12 for x in durs)
    assert [s["duracao_s"] for s in decup] == [3, 3, 3, 15, 6]   # o plano não é alterado


def test_params_do_clipe_v20_nao_reescala(monkeypatch):
    import src.executor as ex
    import src.planner as pl
    monkeypatch.setattr(pl, "reescritor_de_prompt", lambda: None)
    decup = [{"n": 1, "duracao_s": 3}, {"n": 2, "duracao_s": 15}]
    plano = {"clipe": {"motor": "agnes:agnes-video-v2.0", "decupagem": decup}}
    assert [s["duracao_s"] for s in ex._params_de(plano, "clipe")["decupagem"]] == [3, 15]


def test_reajuste_que_falha_tenta_de_novo_e_avisa(tmp_path, monkeypatch, capsys):
    """A falha seguia calada com a decupagem velha, e a música saía cortada."""
    from src import executor
    from src.montagem import _ffprobe_duracao  # noqa: F401 — o módulo precisa existir
    (tmp_path / "faixa-1.mp3").write_bytes(b"x")
    plano = {"clipe": {"decupagem": [{"n": 1, "duracao_s": 5}]}}
    estado = {"partes": {"musica": {"estado": "pronto", "artefato": "faixa-1.mp3"}}}
    vezes = []

    def falha(*a, **k):
        vezes.append(1)
        raise ValueError("JSON torto")
    monkeypatch.setattr("src.montagem._ffprobe_duracao", lambda f: 235.0)
    monkeypatch.setattr(executor, "_medir_nucleo", lambda w, f: None)
    monkeypatch.setattr("src.planner.reajustar_decupagem", falha)
    assert executor._reajustar_pela_faixa(tmp_path, plano, estado) is plano
    saida = capsys.readouterr().out
    assert len(vezes) == 2 and "toca inteira mesmo assim" in saida

    monkeypatch.setattr("src.planner.reajustar_decupagem",
                        lambda *a, **k: vezes.append(1) or (falha() if len(vezes) == 3 else {"novo": True}))
    assert executor._reajustar_pela_faixa(tmp_path, plano, estado) == {"novo": True}
