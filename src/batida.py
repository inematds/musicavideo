"""A BATIDA da faixa, medida na onda — e não o BPM que o plano pediu.

O BPM do plano é um pedido ao Suno, e ele nem sempre obedece. Para cortar na batida
é preciso saber onde ela está nesta faixa, segundo a segundo. Quem mede é o
`librosa` (processamento de sinal, sem modelo e sem rede), que já mora no venv do
inemavox: o motor continua só com a biblioteca padrão e o chama por fora.

Falhar aqui não pode custar o clipe: sem batida, o corte fica no ponto planejado.
"""
import json
import math
import os
import subprocess
from pathlib import Path

PY_AUDIO = Path.home() / "projetos/inemavox/venv/bin/python"

_MEDE = """
import json, sys
import librosa, numpy as np
y, sr = librosa.load(sys.argv[1], sr=22050, mono=True)
forca = librosa.onset.onset_strength(y=y, sr=sr)
bpm, quadros = librosa.beat.beat_track(onset_envelope=forca, sr=sr, trim=False)
print(json.dumps({"bpm": round(float(np.atleast_1d(bpm)[0]), 1),
                  "batidas": [round(float(t), 3) for t in librosa.frames_to_time(quadros, sr=sr)]}))
"""


def _python() -> Path:
    return Path(os.environ.get("MUSICAVIDEO_PY_AUDIO") or PY_AUDIO)


def _limpa(d) -> dict | None:
    """A medida só vale inteira: qualquer coisa fora do formato conta como "não mediu"."""
    def numero(x) -> bool:
        return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)
    if not isinstance(d, dict) or not numero(d.get("bpm")) or not isinstance(d.get("batidas"), list):
        return None
    if not all(numero(x) and x >= 0 for x in d["batidas"]):
        return None
    return {"bpm": float(d["bpm"]), "batidas": [float(x) for x in d["batidas"]]}


def medir(faixa: Path, log=print) -> dict:
    """`{"bpm": 118.4, "batidas": [0.52, 1.03, …]}`; vazio se não der para medir.

    O resultado fica em `raw/batida-<faixa>.json` e vale enquanto a faixa for a
    mesma (tamanho e data), porque remontar um clipe não muda a música dele.
    """
    faixa = Path(faixa)
    vazio = {"bpm": None, "batidas": []}
    try:
        st = faixa.stat()
    except OSError:
        return vazio
    marca = [st.st_size, st.st_mtime_ns]
    guardado = faixa.parent / "raw" / f"batida-{faixa.stem}.json"
    try:
        velho = json.loads(guardado.read_text(encoding="utf-8"))
        if isinstance(velho, dict) and velho.get("faixa") == marca and _limpa(velho):
            return _limpa(velho)
    except (OSError, ValueError):
        pass
    py = _python()
    if not py.exists():
        log(f"batida: {py} não existe — os cortes ficam no ponto planejado")
        return vazio
    try:
        r = subprocess.run([str(py), "-c", _MEDE, str(faixa)], capture_output=True,
                           text=True, timeout=180)
        d = _limpa(json.loads(r.stdout.strip().splitlines()[-1])) if r.returncode == 0 else None
        motivo = "" if d else (r.stderr.strip().splitlines() or ["resposta sem a medida"])[-1][:120]
    except (subprocess.TimeoutExpired, OSError, ValueError, IndexError) as e:
        d, motivo = None, type(e).__name__
    if not d:
        log(f"batida: não deu para medir {faixa.name} ({motivo}) — "
            f"os cortes ficam no ponto planejado")
        return vazio
    try:
        guardado.parent.mkdir(parents=True, exist_ok=True)
        guardado.write_text(json.dumps({"faixa": marca, **d}), encoding="utf-8")
    except OSError:
        pass
    return d
