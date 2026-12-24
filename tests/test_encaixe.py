"""O encaixe: cada faixa com o vídeo do tamanho dela, cortado na batida dela."""
import json
import subprocess
from pathlib import Path

import pytest

from src.encaixe import (ESTICA_MAX, FPS, LONGE, EncaixeError, Plano, com_reprises, encaixar,
                         na_batida, pontos_de_corte, pulso_de, que_cabem, secao_do_shot, shots_de)
from src.montagem import _ffprobe_duracao, montar_todas


def _planos(n, dur=5.0, secao="verso"):
    return [Plano(Path(f"shot-{i:02d}.mp4"), dur, secao) for i in range(1, n + 1)]


def _shot(alvo: Path, segundos: float, cor="red"):
    alvo.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
                    f"color=c={cor}:s=320x180:d={segundos}:r=24", "-c:v", "libx264",
                    "-pix_fmt", "yuv420p", str(alvo)], check=True)


def _audio(alvo: Path, segundos: float):
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
                    f"sine=frequency=440:duration={segundos}", "-c:a", "libmp3lame", str(alvo)], check=True)


def _volume(arq: Path, ini: float, dur: float) -> float:
    r = subprocess.run(["ffmpeg", "-v", "info", "-ss", str(ini), "-t", str(dur), "-i", str(arq),
                        "-af", "volumedetect", "-f", "null", "-"], capture_output=True, text=True)
    return float(r.stderr.split("mean_volume:")[1].split("dB")[0])


# ------------------------------------------------------------------ reprises

def test_material_que_sobra_nao_repete_nada():
    assert com_reprises(_planos(36), 170) == _planos(36)


def test_falta_de_material_vira_reprise_e_nao_camera_lenta():
    """O caso medido: 36 planos somando 180 s para uma faixa de 234,8 s (MVD#135)."""
    saida = com_reprises(_planos(36), 234.8)
    reprises = [p for p in saida if p.reprise]
    assert 11 <= len(reprises) <= 13
    assert sum(p.dur for p in saida) >= 234.8                 # ninguém precisa esticar
    assert [p for p in saida if not p.reprise] == _planos(36)  # a ordem original fica


def test_reprise_volta_longe_do_original_e_nunca_no_fim():
    saida = com_reprises(_planos(36), 234.8)
    onde = {p.arquivo.name: i for i, p in enumerate(saida) if not p.reprise}
    for i, p in enumerate(saida):
        if p.reprise:
            assert i - onde[p.arquivo.name] >= LONGE
    assert not saida[-1].reprise
    assert not any(a.reprise and b.reprise for a, b in zip(saida, saida[1:]))


def test_reprise_prefere_o_mesmo_tipo_de_trecho():
    planos = [Plano(Path(f"shot-{i:02d}.mp4"), 5.0, s) for i, s in enumerate(
        ["verso 1"] * 6 + ["refrão 1"] * 6 + ["verso 2"] * 6 + ["refrão final"] * 6, 1)]
    saida = com_reprises(planos, 135)
    no_final = [p for i, p in enumerate(saida[:-1])
                if p.reprise and saida[i + 1].secao == "refrão final"]
    assert no_final and all("refrão" in p.secao for p in no_final)


def test_poucos_planos_nao_estouram():
    assert com_reprises([], 10) == []
    for n in (1, 2):                      # um só plano reveza com o próprio espelho
        saida = com_reprises(_planos(n), 60)
        assert sum(p.dur for p in saida) >= 60 and any(p.reprise for p in saida)
    assert sum(p.dur for p in com_reprises(_planos(4), 60)) > 20


# ------------------------------------------------------------ pontos de corte

def test_musica_curta_demais_tira_planos_e_nunca_da_duracao_negativa():
    """36 planos para 10 s: o arredondamento somado deixava o último com -5 quadros."""
    for total in (2.5, 10.0, 10.03, 43.3):
        planos = que_cabem(_planos(36), total)
        cortes = pontos_de_corte([p.dur for p in planos], total, [i * 0.37 for i in range(200)])
        quadros = [round((b - a) * FPS) for a, b in zip([0.0] + cortes, cortes)]
        assert min(quadros) >= 1 and sum(quadros) == round(total * FPS)
    assert [p.arquivo.name for p in que_cabem(_planos(36), 6)][::4] == ["shot-01.mp4", "shot-36.mp4"]


@pytest.mark.parametrize("total", [150.0, 180.0, 183.3, 144.31])
def test_os_cortes_somam_a_musica_no_quadro_exato(total):
    duracoes = [3.0, 5.0, 8.0, 4.4] * 9
    cortes = pontos_de_corte(duracoes, total)
    assert cortes[-1] == pytest.approx(total, abs=0.5 / FPS)
    assert all(b > a for a, b in zip(cortes, cortes[1:]))
    assert all(abs(c * FPS - round(c * FPS)) < 1e-6 for c in cortes)


def test_o_corte_cai_na_batida():
    for bpm in (70, 99.4, 128, 146):
        batidas = [round(i * 60 / bpm, 3) for i in range(700)]
        for total in (150, 180, 234.8):
            planos = com_reprises(_planos(36), total, pulso_de(batidas))
            cortes = pontos_de_corte([p.dur for p in planos], total, batidas)
            assert na_batida(cortes, batidas) >= 0.95, (bpm, total)


def test_nenhum_plano_estica_alem_do_que_se_percebe():
    batidas = [round(i * 60 / 70, 3) for i in range(400)]        # lenta: batida longe
    planos = com_reprises(_planos(40, 4.0), 200, pulso_de(batidas))
    cortes = pontos_de_corte([p.dur for p in planos], 200, batidas)
    for p, a, b in zip(planos, [0.0] + cortes, cortes):
        assert b - a <= p.dur * ESTICA_MAX + 1 / FPS


@pytest.mark.parametrize("quantos, dur, total", [(1, 1.0, 3), (2, 1.0, 6), (1, 5.0, 200), (3, 0.7, 30),
                                                 (36, 5.0, 234.8), (40, 1.5, 180)])
def test_o_limite_de_6_por_cento_vale_ate_nos_casos_extremos(quantos, dur, total):
    for batidas in ([], [i * 0.61 for i in range(500)]):
        planos = que_cabem(com_reprises(_planos(quantos, dur), total, pulso_de(batidas)), total)
        cortes = pontos_de_corte([p.dur for p in planos], total, batidas)
        for p, x, y in zip(planos, [0.0] + cortes, cortes):
            assert y - x <= p.dur * ESTICA_MAX + 1 / FPS


def test_a_conta_de_quantos_cabem_usa_o_mesmo_alvo_dos_cortes():
    """73 planos de um quadro para 3,01 s: a música tem 72 quadros, e exigir 73 travava a montagem."""
    planos = [Plano(Path(f"s{i}"), 1 / FPS) for i in range(73)]
    ficam = que_cabem(com_reprises(planos, 3.01), 3.01)
    assert len(ficam) == 72 and len(pontos_de_corte([p.dur for p in ficam], 3.01)) == 72


def test_tirar_planos_nao_deixa_menos_imagem_que_musica():
    """Shots de 1, 5 e 1 s para 3 s: sobravam os dois de 1 s, 50% mais lentos."""
    planos = [Plano(Path(f"s{i}"), d) for i, d in enumerate((1.0, 5.0, 1.0))]
    ficam = que_cabem(com_reprises(planos, 3.0), 3.0)
    cortes = pontos_de_corte([p.dur for p in ficam], 3.0)
    for p, a, b in zip(ficam, [0.0] + cortes, cortes):
        assert round((b - a) * FPS) <= int(p.dur * ESTICA_MAX * FPS)
    # Um shot que não chega a um quadro não pode prender a conta para sempre.
    assert com_reprises([Plano(Path("s"), 0.03)], 10) == [Plano(Path("s"), 0.03)]


def test_sem_batida_vale_o_ritmo_da_decupagem():
    cortes = pontos_de_corte([2.0, 8.0, 2.0, 8.0], 10.0)
    assert cortes == pytest.approx([1.0, 5.0, 6.0, 10.0], abs=0.05)
    assert na_batida(cortes, []) == 0.0


# --------------------------------------------------------------- com o ffmpeg

def test_shot_que_falta_nao_troca_a_secao_dos_outros(tmp_path):
    for n in (1, 3):
        (tmp_path / "raw").mkdir(exist_ok=True)
        (tmp_path / "raw" / f"shot-{n:02d}.mp4").write_bytes(b"x")
    (tmp_path / "raw" / "shot-03-alt.mp4").write_bytes(b"x")     # tentativa guardada
    dec = [{"n": 1, "secao": "intro"}, {"n": 2, "secao": "verso"}, {"n": 3, "secao": "refrão"}]
    assert [secao_do_shot(s, dec) for s in shots_de(tmp_path)] == ["intro", "refrão"]


def test_cada_faixa_sai_inteira_com_o_proprio_video(tmp_path):
    """O defeito de 57 versões do acervo: a faixa longa era cortada, a curta ficava muda."""
    for n, cor in enumerate(["red", "green", "blue", "white"], 1):
        _shot(tmp_path / "raw" / f"shot-{n:02d}.mp4", 2, cor)
    _shot(tmp_path / "bruto.mp4", 8)
    _audio(tmp_path / "faixa-1.mp3", 6)
    _audio(tmp_path / "faixa-2.mp3", 13)
    meta = montar_todas(tmp_path, tmp_path / "bruto.mp4", aprovada="faixa-2.mp3")
    for n, segundos in ((1, 6), (2, 13)):
        clipe = tmp_path / f"clipe-{n}.mp4"
        assert _ffprobe_duracao(clipe) == pytest.approx(segundos, abs=0.15)
        assert _volume(clipe, segundos - 1, 0.9) > -30          # a música toca até o fim
    assert meta["metas"]["faixa-2.mp3"]["encaixe"]["reprises"] >= 1
    assert meta["metas"]["faixa-1.mp3"]["encaixe"]["reprises"] == 0
    assert not [p for p in (tmp_path / "raw").iterdir() if p.name.startswith(".")]


def test_o_indice_do_mp4_vem_no_comeco(tmp_path):
    _shot(tmp_path / "bruto.mp4", 3)
    _audio(tmp_path / "faixa-1.mp3", 3)
    montar_todas(tmp_path, tmp_path / "bruto.mp4")
    b = (tmp_path / "clipe-1.mp4").read_bytes()
    assert b.index(b"moov") < b.index(b"mdat")


def test_encaixe_que_falha_nao_perde_o_clipe(tmp_path, capsys):
    (tmp_path / "raw").mkdir()
    (tmp_path / "raw" / "shot-01.mp4").write_bytes(b"lixo")
    _shot(tmp_path / "bruto.mp4", 5)
    _audio(tmp_path / "faixa-1.mp3", 9)
    _audio(tmp_path / "faixa-2.mp3", 3)
    meta = montar_todas(tmp_path, tmp_path / "bruto.mp4")
    assert "não deu para encaixar" in capsys.readouterr().out and "encaixe" not in meta
    for n, s in ((1, 9), (2, 3)):          # nem na reserva a música sai cortada ou muda
        assert _ffprobe_duracao(tmp_path / f"clipe-{n}.mp4") == pytest.approx(s, abs=0.15)
        assert _volume(tmp_path / f"clipe-{n}.mp4", s - 0.8, 0.7) > -30
    with pytest.raises(EncaixeError):
        encaixar([], [], 10, tmp_path / "x.mp4")


# ------------------------------------------------------------------- a batida

def test_batida_mede_uma_vez_e_guarda(tmp_path, monkeypatch):
    from src import batida
    falso = tmp_path / "py"
    falso.write_text("#!/bin/bash\necho x >> " + str(tmp_path / "chamadas") +
                     "\necho '{\"bpm\": 99.4, \"batidas\": [0.5, 1.1]}'\n")
    falso.chmod(0o755)
    monkeypatch.setenv("MUSICAVIDEO_PY_AUDIO", str(falso))
    f = tmp_path / "faixa-1.mp3"
    f.write_bytes(b"som")
    assert batida.medir(f) == {"bpm": 99.4, "batidas": [0.5, 1.1]}
    assert batida.medir(f)["bpm"] == 99.4
    assert (tmp_path / "chamadas").read_text().count("x") == 1
    f.write_bytes(b"outro som")                                  # faixa trocada: mede de novo
    batida.medir(f)
    assert (tmp_path / "chamadas").read_text().count("x") == 2


def test_sem_quem_meca_a_batida_o_clipe_segue(tmp_path, monkeypatch, capsys):
    from src import batida
    monkeypatch.setenv("MUSICAVIDEO_PY_AUDIO", str(tmp_path / "nao-existe"))
    f = tmp_path / "faixa-1.mp3"
    f.write_bytes(b"som")
    assert batida.medir(f) == {"bpm": None, "batidas": []}
    assert "ponto planejado" in capsys.readouterr().out


@pytest.mark.parametrize("resposta", ["[]", '{"bpm": null, "batidas": []}', '{"bpm": 90, "batidas": ["x"]}',
                                      "NaN", "lixo", ""])
def test_medidor_que_responde_lixo_nao_derruba_a_montagem(tmp_path, monkeypatch, resposta):
    from src import batida
    falso = tmp_path / "py"
    falso.write_text(f"#!/bin/bash\necho '{resposta}'\n")
    falso.chmod(0o755)
    monkeypatch.setenv("MUSICAVIDEO_PY_AUDIO", str(falso))
    (tmp_path / "faixa-1.mp3").write_bytes(b"som")
    assert batida.medir(tmp_path / "faixa-1.mp3") == {"bpm": None, "batidas": []}
    (tmp_path / "raw").mkdir()
    (tmp_path / "raw" / "batida-faixa-1.json").write_text("[]")
    assert batida.medir(tmp_path / "faixa-1.mp3")["batidas"] == []


def test_shot_com_som_mais_longo_que_a_imagem(tmp_path):
    _shot(tmp_path / "v.mp4", 1)
    _audio(tmp_path / "a.mp3", 5)
    s = tmp_path / "raw" / "shot-01.mp4"
    s.parent.mkdir()
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(tmp_path / "v.mp4"), "-i", str(tmp_path / "a.mp3"),
                    "-c:v", "copy", "-c:a", "aac", str(s)], check=True)
    encaixar([s], ["intro"], 4.0, tmp_path / "x.mp4")
    assert _ffprobe_duracao(tmp_path / "x.mp4") == pytest.approx(4.0, abs=0.05)


def test_segunda_faixa_que_falha_nao_estraga_o_clipe_que_ja_existia(tmp_path):
    from src.montagem import MontagemError
    _shot(tmp_path / "bruto.mp4", 3)
    _audio(tmp_path / "faixa-1.mp3", 3)
    montar_todas(tmp_path, tmp_path / "bruto.mp4")
    antes = (tmp_path / "clipe.mp4").read_bytes()
    (tmp_path / "faixa-2.mp3").write_bytes(b"lixo")
    with pytest.raises(MontagemError):
        montar_todas(tmp_path, tmp_path / "bruto.mp4")
    assert (tmp_path / "clipe.mp4").read_bytes() == antes == (tmp_path / "clipe-1.mp4").read_bytes()
    assert not [p for p in tmp_path.rglob(".*") if p.is_file()]


def test_trocar_para_a_faixa_2_so_reaponta(tmp_path):
    from src.montagem import apontar_clipe
    for n in (1, 2, 3):
        _shot(tmp_path / "raw" / f"shot-{n:02d}.mp4", 2)
    _audio(tmp_path / "faixa-1.mp3", 5)
    _audio(tmp_path / "faixa-2.mp3", 7)
    montar_todas(tmp_path, tmp_path / "raw" / "shot-01.mp4", aprovada="faixa-1.mp3")
    apontar_clipe(tmp_path, tmp_path / "clipe-2.mp4")
    assert (tmp_path / "clipe.mp4").samefile(tmp_path / "clipe-2.mp4")
    apontar_clipe(tmp_path, tmp_path / "clipe-2.mp4")            # repetir não quebra
    assert (tmp_path / "clipe.mp4").samefile(tmp_path / "clipe-2.mp4")


def test_recorta_deixa_cada_faixa_inteira(tmp_path, monkeypatch, capsys):
    from src import main
    monkeypatch.setattr(main, "out_dir", lambda: tmp_path)
    w = tmp_path / "p"
    for n in (1, 2, 3):
        _shot(w / "raw" / f"shot-{n:02d}.mp4", 2)
    _audio(w / "faixa-1.mp3", 5)
    _audio(w / "faixa-2.mp3", 20)           # além do que o slowmo alcança
    assert main._cmd_recorta(["p", "--ritmo", "variado"]) == 0
    for n, s in ((1, 5), (2, 20)):
        assert _ffprobe_duracao(tmp_path / "p-variado" / f"clipe-{n}.mp4") == pytest.approx(s, abs=0.2)
    (tmp_path / "p-variado" / "faixa-2.mp3").unlink()
    (w / "faixa-2.mp3").write_bytes(b"lixo")
    assert main._cmd_recorta(["p", "--ritmo", "variado"]) == 1

