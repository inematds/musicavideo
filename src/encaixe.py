"""ENCAIXE: um vídeo para CADA faixa, do tamanho dela e cortado na batida dela.

O Suno entrega duas faixas por pedido, com durações diferentes. A montagem dava o
MESMO vídeo às duas, e quem mandava no tamanho era o vídeo: a faixa mais longa era
cortada antes do fim (até 62 s) e a mais curta deixava o final mudo (até 44 s).
Medido em 2026-12-22: 57 das 106 versões do acervo, 14 delas aprovadas.

Aqui quem manda é a MÚSICA, e nada é gerado de novo — só ffmpeg em cima dos shots
que já estão no disco:

- falta música para o vídeo: cada plano perde um pouco, e fica o miolo dele;
- falta vídeo para a música: entram REPRISES, planos do próprio clipe que voltam
  espelhados e mais fechados na segunda metade, longe de onde apareceram. É o que
  todo videoclipe faz no refrão final. Câmera lenta seria mais simples e foi a
  primeira tentativa: para cobrir 55 s, 26 de 36 planos ficavam arrastados.
- o corte cai na batida mais próxima, medida na onda da própria faixa. Antes eram
  30% dos cortes perto de uma batida, contra 28% do acaso.
"""
import math
import re
import shutil
import subprocess
import tempfile
from bisect import bisect_left, bisect_right
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path

from src.recorte import peso_da_secao

FPS = 24
PISO_S = 1.2          # plano mais curto que isto não se lê
ESTICA_MAX = 1.06     # até 6% mais lento ninguém percebe: é a folga para achar a batida
SOBRA = 1.01          # material a mais que a música: sem ela, o corte não tem para onde andar
LONGE = 6             # uma reprise fica a pelo menos tantos planos do original
ZOOM_REPRISE = 1.14
PUXA_MAX_S = 0.6      # batida mais longe que isto do ponto planejado não puxa o corte
PARALELO = 4          # pedaços ao mesmo tempo, com 2 threads cada: a máquina é dividida


class EncaixeError(RuntimeError):
    pass


@dataclass(frozen=True)
class Plano:
    arquivo: Path
    dur: float
    secao: str = ""
    reprise: bool = False


def shots_de(w: Path) -> list[Path]:
    """Os shots prontos, pela ordem do NÚMERO no nome (faltar um não troca os outros)."""
    achados = [(int(m.group(1)), p) for p in (Path(w) / "raw").glob("shot-*.mp4")
               if (m := re.fullmatch(r"shot-(\d+)", p.stem))]
    return [p for _, p in sorted(achados)]


def secao_do_shot(arquivo: Path, decupagem: list[dict]) -> str:
    """A seção pelo `n` do shot — e não pela posição na pasta, que anda se um faltar."""
    m = re.fullmatch(r"shot-(\d+)", Path(arquivo).stem)
    n = int(m.group(1)) if m else None
    for s in decupagem:
        if s.get("n") == n:
            return str(s.get("secao") or "")
    return ""


def _alcance(p: Plano) -> int:
    """Quantos quadros este plano cobre no máximo, já com os 6% de folga."""
    return math.floor(p.dur * ESTICA_MAX * FPS)


def pulso_de(batidas: list[float] | None) -> float:
    """O intervalo típico entre duas batidas, em segundos (0 = não medido)."""
    b = sorted(batidas or [])
    vaos = sorted(y - x for x, y in zip(b, b[1:]) if y > x)
    return vaos[len(vaos) // 2] if vaos else 0.0


def com_reprises(planos: list[Plano], total: float, pulso: float = 0.0) -> list[Plano]:
    """Acrescenta planos do próprio clipe até o material cobrir `total` com sobra.

    O que conta é o tempo que cada plano rende EM BATIDAS: um de 5 s numa música com
    batida a cada 0,6 s dura 8 batidas (4,8 s) e nunca 9. Contar 5 s deixava o atraso
    crescer plano a plano, e os últimos cortes perdiam a batida. A reprise
    prefere voltar no mesmo tipo de trecho (refrão no refrão), nunca perto do
    original, nunca duas seguidas enquanto houver lugar, e nunca no lugar do último
    plano: o fim é o fim.
    """
    def rende(p: Plano) -> float:
        maximo = _alcance(p) / FPS                      # em quadros inteiros
        em_batidas = math.floor(maximo / pulso) * pulso if pulso else 0
        return em_batidas or min(p.dur, maximo)

    material = sum(rende(p) for p in planos)
    n = len(planos)
    falta = total * SOBRA - material
    if not n or falta <= 0 or material <= 0:
        return list(planos)
    if n < 3:                    # um ou dois planos: revezam com o próprio espelho
        saida, k = list(planos), 0
        while sum(rende(p) for p in saida) < total * SOBRA:
            saida.append(replace(planos[k % n], reprise=(k // n) % 2 == 0))
            k += 1
        return saida
    quantas = math.ceil(falta / (material / n))
    # As reprises moram na segunda metade; se não couberem, o começo da faixa delas recua.
    inicio = max(min(LONGE, n - 1), n // 2)
    while n - inicio < quantas and inicio > min(LONGE, n - 1):
        inicio -= 1
    vagas = n - inicio
    onde: dict[int, int] = {}                   # antes de qual plano → quantas entram ali
    for k in range(quantas):
        pos = inicio + (k * vagas) // quantas if quantas <= vagas else inicio + k % vagas
        onde[pos] = onde.get(pos, 0) + 1

    usos = [0] * n
    saida: list[Plano] = []
    for i, plano in enumerate(planos):
        for _ in range(onde.get(i, 0)):
            forte = peso_da_secao(plano.secao) < 1
            fontes = [j for j in range(n) if j <= i - LONGE] or \
                     [j for j in range(n) if abs(j - i) > 1] or list(range(n))
            j = min(fontes, key=lambda j: (usos[j],
                                           (peso_da_secao(planos[j].secao) < 1) != forte, j))
            usos[j] += 1
            saida.append(replace(planos[j], reprise=True))
        saida.append(plano)
    # A conta foi pela média; se as escolhidas eram curtas, entram mais, antes do último.
    k = 0
    while sum(rende(p) for p in saida) < total * SOBRA:
        saida.insert(len(saida) - 1, replace(planos[k % n], reprise=True))
        k += 1
    return saida


def que_cabem(planos: list[Plano], total: float) -> list[Plano]:
    """Música curta demais para tantos planos: saem alguns, espalhados. O primeiro e
    o último ficam, porque são eles que abrem e fecham a história.

    Se houve reprise, é porque faltava material: aí não sai ninguém, senão voltava a
    câmera lenta que ela evita.
    """
    n = len(planos)
    if any(p.reprise for p in planos):
        return list(planos)
    cabem = max(1, int(total / min(PISO_S, sum(p.dur for p in planos) / n))) if n else 0
    if n <= cabem:
        return list(planos)
    # Tirar planos não pode deixar menos imagem do que música: se os que ficaram são
    # curtos demais para cobri-la, fica mais um, até cobrir.
    for c in range(cabem, n):
        ficam = [planos[round(k * (n - 1) / (c - 1))] for k in range(c)] if c > 1 else \
                [max(planos, key=lambda p: p.dur)]
        if sum(_alcance(p) for p in ficam) >= round(total * FPS):      # o alvo de `pontos_de_corte`
            return ficam
    return list(planos)


def pontos_de_corte(duracoes: list[float], total: float,
                    batidas: list[float] | None = None) -> list[float]:
    """O instante em que cada plano acaba, em segundos, já no quadro exato.

    O alvo é proporcional ao plano original — o ritmo que a decupagem escolheu é
    mantido — e a batida mais próxima puxa o corte para ela. Dois limites valem
    sempre que a conta permite: o plano não estica além de `ESTICA_MAX`, e o que
    sobra para os seguintes cabe neles. Sem batidas, vale o alvo.

    A conta é em QUADROS inteiros, e cada plano que ainda vem tem o seu reservado:
    em segundos, o arredondamento se somava e o último plano chegava a dar negativo.
    """
    n = len(duracoes)
    fim = round(total * FPS)
    if not n:
        return []
    if fim < n:
        raise EncaixeError(f"{n} planos não cabem em {total:.1f}s")
    batidas = sorted(batidas or [])
    fator = total / sum(duracoes)
    maximos = [max(1, math.floor(max(d * ESTICA_MAX, d * fator) * FPS)) for d in duracoes]
    minimos = [max(1, math.floor(min(PISO_S, d * min(fator, 1)) * FPS)) for d in duracoes]
    cortes, alvo, ini = [], 0.0, 0
    for i in range(n - 1):
        alvo += duracoes[i] * fator * FPS
        restam = n - 1 - i
        menor = max(ini + minimos[i], fim - sum(maximos[i + 1:]))
        maior = min(ini + maximos[i], fim - sum(minimos[i + 1:]))
        ponto = min(max(round(alvo), menor), max(menor, maior))
        perto = batidas[bisect_left(batidas, menor / FPS):bisect_right(batidas, maior / FPS)]
        if perto:
            b = min(perto, key=lambda x: abs(x - ponto / FPS))
            if abs(b - ponto / FPS) <= PUXA_MAX_S:
                ponto = round(b * FPS)
        ponto = min(max(ponto, ini + 1), fim - restam)      # um quadro para cada um que vem
        cortes.append(ponto / FPS)
        ini = ponto
    return cortes + [fim / FPS]


def na_batida(cortes: list[float], batidas: list[float], folga_s: float = 0.07) -> float:
    """A fração dos cortes internos a até `folga_s` de uma batida."""
    internos = cortes[:-1]
    if not internos or not batidas:
        return 0.0
    b = sorted(batidas)

    def perto(c: float) -> bool:
        i = bisect_left(b, c)
        return any(abs(c - b[j]) <= folga_s for j in (i - 1, i) if 0 <= j < len(b))
    return sum(perto(c) for c in internos) / len(internos)


def _roda(cmd: list[str], limite_s: int) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=limite_s)
    except subprocess.TimeoutExpired:
        raise EncaixeError(f"{cmd[0]} não terminou em {limite_s}s")


def _sonda(arq: Path, campos: str, *extra: str) -> list[str]:
    r = _roda(["ffprobe", "-v", "quiet", "-select_streams", "v:0", *extra,
               "-show_entries", campos, "-of", "csv=p=0:nk=1", str(arq)], 60)
    return [x for x in re.split(r"[,\s]+", r.stdout.strip()) if x]


def _duracao(arq: Path) -> float:
    """A duração da IMAGEM: o arquivo pode ter som mais comprido que ela."""
    for campos in ("stream=duration", "format=duration"):
        try:
            d = float(_sonda(arq, campos)[0])
            if d > 0:
                return d
        except (IndexError, ValueError):
            continue
    raise EncaixeError(f"ffprobe não leu {Path(arq).name}")


def _quadros(arq: Path) -> int:
    try:
        return int(_sonda(arq, "stream=nb_read_packets", "-count_packets")[0])
    except (IndexError, ValueError):
        return 0


def _pedaco(p: Plano, quadros: int, tamanho: tuple[int, int], alvo: Path) -> Path:
    """Um plano no tamanho exato, em QUADROS — e conferido: `-frames:v` é um teto,
    não uma promessa, e um pedaço curto calaria o fim da música."""
    usado = quadros / FPS
    larg, alt = tamanho
    # Sobra material: fica o miolo — plano de IA demora a engrenar e desanda no fim.
    inicio = max(0.0, (p.dur - usado) * 0.35)
    vf = []
    if usado > p.dur:
        vf.append(f"setpts={usado / p.dur:.5f}*PTS")
    if p.reprise:
        vf += ["hflip", f"crop=iw/{ZOOM_REPRISE}:ih/{ZOOM_REPRISE}:(iw-ow)/2:(ih-oh)*0.35"]
    vf += [f"scale={larg}:{alt}:force_original_aspect_ratio=increase", f"crop={larg}:{alt}",
           "setsar=1", f"fps={FPS}", f"tpad=stop_mode=clone:stop_duration={usado:.2f}", "format=yuv420p"]
    r = _roda(["ffmpeg", "-y", "-v", "error", "-threads", "2", "-ss", f"{inicio:.3f}",
               "-i", str(p.arquivo), "-an", "-vf", ",".join(vf), "-filter_threads", "1",
               "-frames:v", str(quadros), "-c:v", "libx264", "-preset", "fast", "-crf", "21",
               "-threads", "2", str(alvo)], 600)
    if r.returncode != 0 or not alvo.exists():
        raise EncaixeError(f"ffmpeg falhou em {p.arquivo.name}: {r.stderr[-300:]}")
    feitos = _quadros(alvo)
    if feitos != quadros:
        raise EncaixeError(f"{p.arquivo.name} rendeu {feitos} quadros de {quadros}")
    return alvo


def encaixar(shots: list[Path], secoes: list[str], total_s: float, destino: Path,
             batidas: list[float] | None = None) -> dict:
    """Monta o vídeo (sem som) que dura exatamente `total_s`. Devolve o relatório."""
    if not shots:
        raise EncaixeError("nenhum shot para encaixar")
    originais = [p for p in (Plano(Path(s), _duracao(s), sec) for s, sec in zip(shots, secoes))
                 if _alcance(p) > 0]
    if not originais:
        raise EncaixeError("os shots não têm imagem que chegue a um quadro")
    planos = que_cabem(com_reprises(originais, total_s, pulso_de(batidas)), total_s)
    cortes = pontos_de_corte([p.dur for p in planos], total_s, batidas)
    quadros = [round((b - a) * FPS) for a, b in zip([0.0] + cortes, cortes)]
    try:
        larg, alt = (int(x) for x in _sonda(shots[0], "stream=width,height")[:2])
    except ValueError:
        raise EncaixeError(f"ffprobe não leu o tamanho de {Path(shots[0]).name}")
    destino.parent.mkdir(parents=True, exist_ok=True)
    # Pasta só desta execução: duas remontagens ao mesmo tempo não apagam uma à outra.
    tmp = Path(tempfile.mkdtemp(prefix=".encaixe-", dir=destino.parent))
    try:
        with ThreadPoolExecutor(PARALELO) as ex:
            partes = list(ex.map(lambda t: _pedaco(t[1], t[2], (larg, alt), tmp / f"p-{t[0]:03d}.mp4"),
                                 zip(range(len(planos)), planos, quadros)))
        lista = tmp / "concat.txt"
        lista.write_text("".join(f"file '{p}'\n" for p in partes), encoding="utf-8")
        junto = tmp / "junto.mp4"
        r = _roda(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0",
                   "-i", str(lista), "-c", "copy", str(junto)], 600)
        if r.returncode != 0 or _quadros(junto) != sum(quadros):
            raise EncaixeError(f"ffmpeg concat falhou: {r.stderr[-300:]}")
        junto.replace(destino)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return {"planos": len(planos), "reprises": sum(p.reprise for p in planos),
            "mais_lento": round(max(q / FPS / p.dur for q, p in zip(quadros, planos)), 3),
            "na_batida": round(na_batida(cortes, batidas or []), 2),
            "cortes_por_minuto": round((len(planos) - 1) / (total_s / 60), 1)}
