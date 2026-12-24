"""Fase 2.5: casar o vídeo dos shots com a faixa — é isso que faz um CLIPE.

Sem esta etapa saem três arquivos soltos: o vídeo carrega só o áudio ambiente
que o gerador inventou por shot, e a música fica de fora.
"""
import subprocess
from pathlib import Path


class MontagemError(RuntimeError):
    pass


def _ffprobe_duracao(arq: Path) -> float:
    r = subprocess.run(["ffprobe", "-v", "quiet", "-show_entries", "format=duration",
                        "-of", "csv=p=0", str(arq)], capture_output=True, text=True)
    try:
        return float(r.stdout.strip())
    except ValueError:
        raise MontagemError(f"ffprobe não leu a duração de {arq.name}: {r.stderr[-200:]}")


def montar(video: Path, faixa: Path, alvo: Path, fade_s: float = 2.0,
           cobrir_musica: bool = False, pela_musica: bool = False) -> dict:
    """Troca o áudio do vídeo pela faixa.

    Com `pela_musica` quem manda é a faixa: ela toca inteira, com o final dela. O
    vídeo normalmente já vem do tamanho certo (ver `video_da_faixa`); se não vier,
    repete até cobrir ou acaba junto com ela. É o que `montar_todas` usa.

    Sem isso, quem manda é o vídeo:

    - vídeo mais curto que a música: por padrão corta a música no tamanho do
      vídeo com fade-out; com `cobrir_musica`, repete o vídeo em loop até a
      música acabar (o vídeo vira pano de fundo do trecho inteiro).
    - vídeo mais longo: a música toca até acabar e o resto do vídeo fica mudo.
    """
    dur_v, dur_a = _ffprobe_duracao(video), _ffprobe_duracao(faixa)
    loop = (cobrir_musica or pela_musica) and dur_v < dur_a - 0.1
    dur_final = dur_a if (loop or pela_musica) else dur_v
    # O fade só existe para esconder um corte. Música que toca até o fim já tem o
    # fim dela — apagá-lo por cima come a última batida.
    corta = dur_final < dur_a - 0.3
    fade = f"afade=t=out:st={max(0.0, dur_final - fade_s):.2f}:d={fade_s}," if corta else ""

    # Escreve ao lado e troca no fim: `clipe.mp4` é um hardlink da versão aprovada, e
    # um ffmpeg interrompido em cima dela estragaria os dois nomes de uma vez.
    parcial = alvo.with_name(f".{alvo.stem}.parcial.mp4")
    cmd = ["ffmpeg", "-y"]
    if loop:
        cmd += ["-stream_loop", "-1"]
    # apad: se o vídeo for mais longo que a música, o resto fica em silêncio em
    # vez de o `-shortest` cortar o vídeo no fim da faixa.
    cmd += ["-i", str(video), "-i", str(faixa),
            "-filter_complex",
            f"[1:a]{fade}apad[a]",
            "-map", "0:v:0", "-map", "[a]",
            "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
            # o índice do mp4 no COMEÇO: no fim do arquivo, o navegador tem de ir
            # buscá-lo lá antes de mostrar o primeiro quadro de um clipe de 65 MB.
            "-movflags", "+faststart",
            "-t", f"{dur_final:.3f}", str(parcial)]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode != 0 or not parcial.exists():
            raise MontagemError(f"ffmpeg falhou na montagem: {r.stderr[-300:]}")
        parcial.replace(alvo)
    finally:
        parcial.unlink(missing_ok=True)
    return {"duracao_video_s": round(dur_v, 2), "duracao_faixa_s": round(dur_a, 2),
            "duracao_final_s": round(_ffprobe_duracao(alvo), 2),
            "video_em_loop": loop}


def faixas_existentes(w: Path) -> list[Path]:
    """As faixas baixadas, na ordem. O Suno entrega duas — às vezes só uma
    (status FIRST_SUCCESS), e slug antigo tem a `faixa.mp3` sozinha."""
    numeradas = sorted(w.glob("faixa-*.mp3"),
                       key=lambda p: int(p.stem.split("-")[-1]) if p.stem.split("-")[-1].isdigit() else 99)
    if numeradas:
        return numeradas
    return [w / "faixa.mp3"] if (w / "faixa.mp3").exists() else []


def apontar_clipe(w: Path, versao: Path) -> Path:
    """`clipe.mp4` é o ponteiro pra versão aprovada — hardlink, não cópia:
    trocar de faixa depois do clipe pronto não pode custar disco nem render."""
    import os
    import shutil
    alvo = w / "clipe.mp4"
    if versao.resolve() == alvo.resolve():
        return alvo
    novo = w / ".clipe.novo.mp4"          # troca de uma vez: nunca há um instante sem clipe
    novo.unlink(missing_ok=True)
    try:
        os.link(versao, novo)
    except OSError:
        shutil.copy2(versao, novo)
    os.replace(novo, alvo)
    novo.unlink(missing_ok=True)          # `replace` entre dois nomes do MESMO arquivo não faz nada
    return alvo


def video_da_faixa(w: Path, faixa: Path, saida: Path) -> dict | None:
    """O vídeo DESTA faixa, do tamanho dela e cortado na batida dela.

    Usa os shots que já estão em `raw/` — não gera nada. Devolve None quando não há
    shots (produção antiga) ou quando o encaixe falha: aí vale o vídeo único, com
    aviso, repetido ou aparado no tamanho da faixa. O clipe não se perde por causa do
    acabamento, e a música toca inteira de qualquer jeito.
    """
    import json
    from src.batida import medir
    from src.encaixe import EncaixeError, encaixar, secao_do_shot, shots_de
    shots = shots_de(w)
    if not shots:
        return None
    try:
        decupagem = json.loads((w / "plano.json").read_text(encoding="utf-8"))["clipe"]["decupagem"]
    except (OSError, ValueError, KeyError, TypeError):
        decupagem = []
    pulso = medir(faixa)
    try:
        rel = encaixar(shots, [secao_do_shot(s, decupagem or []) for s in shots],
                       _ffprobe_duracao(faixa), saida, pulso["batidas"])
    except EncaixeError as e:
        print(f"clipe: não deu para encaixar o vídeo em {faixa.name} ({e}) — "
              f"usando o vídeo único, repetido ou aparado no tamanho dela")
        return None
    return {**rel, "bpm_medido": pulso["bpm"]}


def montar_todas(w: Path, bruto: Path, cobrir_musica: bool = False,
                 aprovada: str | None = None, video_de=video_da_faixa) -> dict:
    """Um vídeo para CADA faixa: `clipe-1.mp4`, `clipe-2.mp4`…

    Cada faixa tem sua duração e sua batida, então cada uma ganha a sua montagem do
    mesmo material (`video_de`). O `bruto` — os shots emendados — é a reserva.
    `clipe.mp4` fica sendo a versão da faixa aprovada.

    Tudo é montado antes de qualquer troca: se a segunda faixa falhar, os clipes que
    já existiam continuam inteiros no lugar.
    """
    faixas = faixas_existentes(w)
    if not faixas:
        raise MontagemError(f"nenhuma faixa em {w}")
    raw = w / "raw"
    raw.mkdir(parents=True, exist_ok=True)
    antiga = len(faixas) == 1 and faixas[0].name == "faixa.mp3"      # slug antigo
    prontos, metas, versoes = [], {}, {}
    try:
        for f in faixas:
            nome = "clipe.mp4" if antiga else f"clipe-{f.stem.split('-')[-1]}.mp4"
            proprio, montado = raw / f".{nome}.sem-musica.mp4", raw / f".{nome}.pronto.mp4"
            prontos.append((montado, w / nome, proprio))
            rel = video_de(w, f, proprio) if video_de else None
            metas[f.name] = montar(proprio if rel else bruto, f, montado, pela_musica=True)
            if rel:
                metas[f.name]["encaixe"] = rel
            versoes[f.name] = nome
        for montado, destino, _ in prontos:
            montado.replace(destino)
    finally:
        for montado, _, proprio in prontos:
            montado.unlink(missing_ok=True)
            proprio.unlink(missing_ok=True)
    if antiga:
        return {"versoes": versoes, "principal": "clipe.mp4", **metas[faixas[0].name]}
    escolhida = aprovada if aprovada in versoes else faixas[0].name
    principal = apontar_clipe(w, w / versoes[escolhida])
    return {"versoes": versoes, "principal": principal.name,
            "faixa_principal": escolhida, "metas": metas, **metas[escolhida]}
