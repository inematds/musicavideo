"""Fase 2: executa as partes aprovadas. Falha de uma parte não derruba as outras."""
import json
import math
import re
import shutil
from pathlib import Path

from src.estado import (carregar_estado, salvar_estado, transicao,
                        marcar_gerando, desmarcar_gerando)
from src.indexer import linha_de, gravar_linha
from src.registry import carregar_registry, resolver_motor
from src.custo import estimar_partes
from providers.base import ProviderError

PARTES = ("musica", "capa", "clipe")
ARTEFATOS = {"musica": "faixa.mp3", "capa": "capa.png", "clipe": "clipe.mp4"}


# "album cover" é um PEDIDO DE TIPOGRAFIA: capa de disco tem letra, e o modelo
# desenha letra — garatuja, porque nenhum gerador escreve de verdade. E não
# adianta pôr no negativo: o flux não tem prompt negativo, ele ignora o campo
# (a Agnes respeita, por isso o defeito só apareceu ao trocar de motor, em
# 2026-08-25: 6 de 13 capas vieram com texto falso).
#
# O título é NOSSO — `arte.compor_poster` desenha por cima. Então o que se pede
# ao gerador é a imagem limpa, e isso se diz no positivo.
_TIPOGRAFIA = re.compile(
    r"\b(album cover|album art|cover art|poster art|movie poster|book cover)\b\s*,?\s*",
    re.IGNORECASE)
# Cláusula que FALA de título/texto: some inteira. "space for bold title at the
# bottom" era o pedido mais comum vindo do planejador — e o flux desenhava um
# título em negrito na base, garatuja, exatamente onde o nosso título real vai.
_CLAUSULA_TEXTO = re.compile(r"\b(title|text|typograph\w*|lettering|caption|logo|watermark|signage)\b",
                             re.IGNORECASE)
# A instrução de limpeza NÃO pode conter as palavras que queremos evitar: o
# modelo desenha o que lê, inclusive dentro de uma negação. Então se descreve a
# superfície como limpa, sem nunca nomear letra.
_LIMPO = "clean unmarked surfaces, bare walls and open sky, calm uncluttered lower third"


def prompt_sem_tipografia(prompt: str) -> str:
    """Tira do positivo tudo que PEÇA tipografia — o título é nosso, composto
    por cima em `arte.compor_poster`.

    Não adianta pôr no negativo: o flux (default global de imagem) não tem
    prompt negativo, aceita o campo e ignora. Medido em 2026-08-25: 6 de 13
    capas vieram com texto falso, e as refeitas continuaram vindo enquanto a
    cláusula "space for bold title at the bottom" seguia no prompt.
    """
    limpo = _TIPOGRAFIA.sub("", prompt or "")
    partes = [c.strip() for c in limpo.split(",")]
    partes = [c for c in partes if c and not _CLAUSULA_TEXTO.search(c)]
    if _LIMPO not in ", ".join(partes):
        partes.append(_LIMPO)
    return ", ".join(partes)


def _params_de(plano: dict, parte: str) -> dict:
    p = dict(plano[parte].get("params", {}))
    if parte == "musica":
        p.update({"titulo": plano["titulo"], "letra": plano["musica"]["letra"]["texto"],
                  "estilo": plano["musica"]["estilo"]["prompt_estilo"],
                  "instrumental": plano["musica"]["params"].get("instrumental", False)})
    elif parte == "capa":
        p.update({"prompt": prompt_sem_tipografia(plano["capa"]["prompt_imagem"]),
                  "prompt_negativo": plano["capa"]["prompt_negativo"]})
    elif parte == "clipe":
        p["decupagem"] = plano["clipe"]["decupagem"]
        if "2.5" in str(plano["clipe"].get("motor", "")):
            # agnes-video-2.5-flash só aceita 4..12 s inteiros (o v2.0 saiu da API em
            # 2026-10-13). Reescala aqui, mantendo a soma: shot de 3 s virando 4 s no
            # pedido, 40 vezes, empurra o clipe para longe da música.
            from src.planner import retimar_decupagem_para
            total = sum(float(s.get("duracao_s") or 0) for s in p["decupagem"])
            p["decupagem"] = retimar_decupagem_para([dict(s) for s in p["decupagem"]], total)
        from src.planner import reescritor_de_prompt
        p["reescrever"] = reescritor_de_prompt()   # rede de segurança da cascata
    return p


def _reserva_do_clipe(p: str, plano: dict, reg: dict) -> str | None:
    """A reserva DEFINIDA (INEMA_VIDEO_RESERVA), se for outro motor e estiver no ar. Nome errado levanta antes de gastar."""
    from src.planner import reserva_video
    reserva = reserva_video() if p == "clipe" else None
    if not reserva or reserva == plano["clipe"]["motor"]:
        return None
    ok, motivo = resolver_motor(reg, reserva)[0].disponivel()
    if not ok:
        print(f"clipe: a reserva {reserva} não está disponível ({motivo}); se o principal falhar, para")
        return None
    return reserva


def _params_reserva(reserva: str, pars: dict) -> dict:
    """Os mesmos tempos do principal, para o clipe continuar casado com a música. A Agnes 2.5 só gera inteiros de 4 a 12 s:
    pede o inteiro de cima e o shot é ajustado ao tempo do plano (`duracao_final_s`)."""
    dec = [dict(s) for s in pars.get("decupagem") or []]
    if "2.5-flash" in reserva:
        for s in dec:
            alvo = float(s.get("duracao_s") or 5)
            s["duracao_s"] = min(12, max(4, math.ceil(alvo)))
            s["duracao_final_s"] = alvo
    return {**pars, "decupagem": dec}


def _gerar(p: str, plano: dict, prov, modelo: dict, pars: dict, w: Path, reg: dict, reserva: str | None = None, fora: str = ""):
    """Gera a parte; no clipe, se o principal falhar (ou estiver `fora` do ar), usa a reserva. Sem reserva, a falha sobe."""
    principal = plano[p]["motor"]
    try:
        if fora:
            raise ProviderError(fora)
        return prov.gerar(modelo["id"], {**pars, "tem_reserva": True} if reserva else pars, w)
    except ProviderError as e:
        if not reserva:
            raise
        # Kling → Kling: só com recusa ou falha CONFIRMADA. Um pedido sem resposta pode concluir no site, e refazer cobraria duas vezes.
        from providers.kling import falha_confirmada
        if principal.startswith("kling:") and reserva.startswith("kling:") and not fora and not falha_confirmada(e):
            raise ProviderError(f"{e} — não usei a reserva {reserva}: o pedido pode ter sido aceito e o crédito sairia duas vezes") from e
        gasta = " (gasta crédito da assinatura)" if reserva.startswith("kling:") else ""
        print(f"clipe: {principal} falhou ({str(e)[:200]}); usando a reserva definida: {reserva}{gasta}", flush=True)
        prov_r, modelo_r = resolver_motor(reg, reserva)
        try:
            r = prov_r.gerar(modelo_r["id"], _params_reserva(reserva, pars), w)
        except ProviderError as e2:
            raise ProviderError(f"{principal} falhou ({str(e)[:200]}) e a reserva {reserva} também: {e2}") from e2
        r.meta = {**r.meta, "motor_reserva": reserva, "falha_principal": str(e)[:300]}
        return r


def _reajustar_pela_faixa(w: Path, plano: dict, estado: dict) -> dict:
    """Se a faixa pronta tem duração bem diferente do que o plano chutou, o
    planejador refaz a decupagem ANTES de gerar vídeo — que é o passo caro."""
    from src.planner import precisa_reajuste, reajustar_decupagem
    if estado["partes"]["musica"]["estado"] != "pronto":
        return plano
    faixa = faixa_aprovada(w, estado)
    if faixa is None:
        return plano
    from src.montagem import _ffprobe_duracao, MontagemError
    try:
        dur = _ffprobe_duracao(faixa)
    except MontagemError:
        return plano
    nucleo = _medir_nucleo(w, faixa)
    if not precisa_reajuste(plano, dur):
        return plano
    # Uma segunda chance: quem responde é um modelo, e a falha comum é um JSON torto
    # ou uma decupagem curta demais. Antes a primeira falha seguia calada com o plano
    # velho, e 5 das 6 aprovadas que mais perdem música vieram daí.
    for tentativa in (1, 2):
        try:
            return reajustar_decupagem(w, dur, nucleo=nucleo)
        except (ValueError, RuntimeError) as e:
            print(f"clipe: não deu pra reajustar a decupagem ({e}) — tentativa {tentativa} de 2")
    print(f"clipe: seguindo com a decupagem atual. A música ({dur:.0f}s) toca inteira mesmo assim: "
          f"a montagem repete planos para cobrir o que faltar")
    return plano


def _medir_nucleo(w: Path, faixa: Path) -> dict | None:
    """O trecho de 12s mais forte da faixa, medido na onda (não opinado).

    Serve a duas coisas: dizer ao planejador onde investir o melhor plano, e
    marcar de onde sai o Short (`musicavideo curto <slug>`). Falhar aqui não
    pode custar o clipe — é informação a mais, não requisito.
    """
    import json
    from src.nucleo import nucleo_de, NucleoError
    try:
        n = nucleo_de(faixa)
    except (NucleoError, FileNotFoundError) as erro:
        print(f"núcleo: não deu para medir ({erro})")
        return None
    n["faixa"] = faixa.name
    (w / "nucleo.json").write_text(json.dumps(n, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"núcleo da faixa: {n['inicio_s']}-{n['fim_s']}s "
          f"(energia {n['energia_relativa']:.0%} do pico) — é daí que sai o Short")
    return n


def faixa_aprovada(w: Path, estado: dict | None = None) -> Path | None:
    """A faixa que VOCÊ escolheu — o Suno entrega duas, e o nome varia."""
    if estado is None:
        try:
            estado = carregar_estado(w)
        except (OSError, ValueError):
            estado = None
    if estado:
        art = estado["partes"]["musica"].get("artefato")
        if art and (w / art).exists():
            return w / art
    for nome in ("faixa-1.mp3", "faixa.mp3"):      # fallback p/ slug antigo
        if (w / nome).exists():
            return w / nome
    achadas = sorted(w.glob("faixa*.mp3"))
    return achadas[0] if achadas else None


def _montar_com_a_faixa(w: Path, r, plano: dict):
    """Um clipe sem a música é só um vídeo. Cada faixa ganha a sua montagem dos mesmos
    planos — o Suno entrega duas e você só descobre qual serve ouvindo as duas."""
    from src.montagem import montar_todas, faixas_existentes, MontagemError
    if not faixas_existentes(w):
        print("clipe: nenhuma faixa ainda — clipe fica com o áudio dos shots. "
              "Depois de `faz <slug> musica`, rode `musicavideo monta <slug>`.")
        return r
    estado = carregar_estado(w)
    bruto = w / "raw" / "clipe-sem-musica.mp4"
    r.arquivo.replace(bruto)
    try:
        meta = montar_todas(w, bruto,
                            cobrir_musica=bool(plano["clipe"].get("params", {}).get("cobrir_musica")),
                            aprovada=estado["partes"]["musica"].get("artefato"))
    except MontagemError:
        bruto.replace(r.arquivo)
        raise
    versoes = ", ".join(meta["versoes"].values())
    print(f"clipe: música casada ({meta['duracao_final_s']}s"
          f"{', vídeo em loop' if meta['video_em_loop'] else ''}) — versões: {versoes}")
    r.arquivo = w / "clipe.mp4"
    r.meta.update(meta)
    return r


# O motor da imagem PRÓPRIA da versão 2: local, no DGX, custo zero. Não é o
# motor do plano de propósito — o plano pode estar num provedor pago, e uma
# segunda capa não vale uma segunda cobrança.
MOTOR_CAPA_EXTRA = "inemaimg:flux2-klein"


def crua_da_versao(w: Path, plano: dict, n: int, refaz: bool = False) -> Path | None:
    """Uma IMAGEM nova para a versão n, pelo inemaimg — não o mesmo fundo.

    Antes as duas capas eram a MESMA imagem com um selo diferente no canto: no
    painel elas apareciam lado a lado idênticas, e o selo é o único jeito de
    saber qual é qual. São dois vídeos distintos no canal; cada um merece a sua
    imagem. O prompt é o mesmo (é a mesma música) — o que muda é a geração.

    Devolve None quando o servidor local não responde: a capa da versão cai de
    volta no fundo compartilhado, que é o que existia antes. Segunda capa é
    ganho, não requisito.
    """
    from src.registry import carregar_registry, resolver_motor
    alvo = w / "raw" / f"capa-crua-v{n}.png"
    if alvo.exists() and not refaz:
        return alvo
    # MESMO caminho da capa principal: o prompt passa pelo `prompt_sem_tipografia`.
    # Sem isso o flux desenha garatuja de título no fundo — foi o que saiu no
    # primeiro teste desta função (2026-08-27), exatamente o defeito de
    # 2026-08-25 voltando por uma porta nova.
    prompt = prompt_sem_tipografia((plano.get("capa") or {}).get("prompt_imagem") or "")
    if not prompt:
        return None
    try:
        prov, modelo = resolver_motor(carregar_registry(), MOTOR_CAPA_EXTRA)
    except KeyError as e:
        print(f"capa: {e}")
        return None
    ok, motivo = prov.disponivel()
    if not ok:
        print(f"capa v{n}: sem imagem própria — {motivo}")
        return None
    tmp = w / "raw" / f".v{n}"
    tmp.mkdir(parents=True, exist_ok=True)
    try:
        # O provider grava sempre em `<workdir>/capa.png`: por isso a pasta
        # temporária — a capa principal do slug não pode ser sobrescrita.
        r = prov.gerar(modelo["id"], {"prompt": prompt,
                                      "prompt_negativo": (plano["capa"].get("prompt_negativo") or ""),
                                      "tamanho": "1024x1024"}, tmp)
        alvo.parent.mkdir(parents=True, exist_ok=True)
        Path(r.arquivo).replace(alvo)
        return alvo
    except Exception as e:
        print(f"capa v{n}: geração falhou ({e}) — usando o fundo da capa principal")
        return None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _capas_por_versao(w: Path, plano: dict, bruta: Path, tagline: str) -> None:
    """Uma capa por FAIXA existente — e, da segunda em diante, imagem própria.

    O Suno entrega duas, e as duas viram clipe. A versão 1 fica com o fundo da
    capa principal (é a que já foi aprovada); as seguintes ganham uma imagem
    gerada só para elas, com o mesmo prompt. O título NÃO muda: é a mesma
    música, e nome diferente faria o acervo e a busca mentirem — quem separa as
    duas é o selo VERSÃO.

    Falhar aqui não derruba nada: a capa principal já está pronta.
    """
    from src.arte import compor, ArteError
    faixas = sorted(w.glob("faixa-*.mp3"))
    if len(faixas) < 2:
        return                      # uma faixa só não precisa de selo
    for f in faixas:
        try:
            n = int(f.stem.split("-")[-1])
        except ValueError:
            continue
        fundo = bruta if n == 1 else (crua_da_versao(w, plano, n) or bruta)
        try:
            compor(fundo, plano.get("titulo", ""), plano["capa"].get("paleta"),
                   plano["capa"].get("template", ""), w / f"capa-v{n}.png",
                   tagline=tagline, versao=n)
        except (ArteError, OSError, ValueError) as e:
            print(f"capa: sem a capa da versão {n} ({e})")
            return
    print(f"capa: {len(faixas)} versões marcadas (capa-v1.png…)")


def _compor_arte_da_capa(w: Path, r, plano: dict):
    """A imagem do gerador é o FUNDO; a capa é ela com o título escrito por cima.

    A crua fica guardada em `raw/capa-crua.png` — recompor a arte é de graça,
    gerar imagem de novo não é. Se a composição falhar, a capa paga continua
    valendo: entrega-se a crua com o aviso, em vez de perder a geração."""
    from src.arte import compor, ArteError
    bruta = w / "raw" / "capa-crua.png"
    bruta.parent.mkdir(parents=True, exist_ok=True)
    origem = r.arquivo
    destino = w / "capa.png"
    try:
        bruta.write_bytes(origem.read_bytes())
        tagline = plano["capa"].get("tagline", "")
        compor(bruta, plano.get("titulo", ""), plano["capa"].get("paleta"),
               plano["capa"].get("template", ""), destino, tagline=tagline)
        _capas_por_versao(w, plano, bruta, tagline)
    except (ArteError, OSError, ValueError) as e:
        print(f"capa: sem a camada de tipografia ({e}) — entregando a imagem crua")
        if origem != destino:
            origem.replace(destino)
        r.arquivo = destino
        return r
    print(f"capa: título composto sobre a imagem (crua em {bruta.name})")
    if origem != destino and origem.exists():
        origem.unlink()
    r.arquivo = destino
    r.meta["arte_composta"] = True
    return r


def faz(outdir, slug, partes=None, sim=False, telegram=False,
        motor_override=None, reg=None, sem_revisao=False, aprovar=False) -> int:
    outdir = Path(outdir)
    w = outdir / slug
    if not (w / "plano.json").exists():
        print(f"erro: slug '{slug}' não encontrado em {outdir}")
        return 1
    plano = json.loads((w / "plano.json").read_text(encoding="utf-8"))
    estado = carregar_estado(w)
    if telegram:
        estado["telegram"] = True
    for parte, motor in (motor_override or {}).items():
        plano[parte]["motor"] = motor
    reg = reg or carregar_registry()
    revisao = not sem_revisao
    # `--aprovar`: promove `planejado → aprovado` nas partes que vão rodar.
    #
    # Existe para o fluxo do BOT, onde o portão humano já aconteceu no chat:
    # quem abriu aquele portão aprovou o PLANO inteiro, as três partes. Manter
    # um segundo portão aqui dentro, invisível para quem está no Telegram, foi
    # o que travou o MVD#89 com a faixa paga e nada gerado.
    #
    # Idempotente de propósito: parte que já está `aprovado` (ou adiante) é
    # deixada em paz, senão uma retentativa morreria em TransicaoInvalida.
    if aprovar:
        alvo_aprovar = partes if partes is not None else list(PARTES)
        for p in alvo_aprovar:
            if estado["partes"][p]["estado"] == "planejado":
                # O evento é `ok`, não `aprova`: a máquina é
                # `planejado→(ok)→aprovado→(faz)→gerando→…→(aprova)→pronto`.
                # `aprova` é o portão do ARTEFATO, lá na frente — usá-lo aqui
                # estourava TransicaoInvalida e derrubava a fase (MVD#91).
                transicao(estado, p, "ok")
        salvar_estado(w, estado)
    if partes is None:
        prontas = [p for p in PARTES if estado["partes"][p]["estado"] in ("aprovado", "erro")]
        if not prontas:
            em_revisao = [p for p in PARTES if estado["partes"][p]["estado"] == "revisao"]
            if em_revisao:
                print(f"esperando sua revisão: {', '.join(em_revisao)} — "
                      f"veja com `musicavideo revisa {slug}`")
                return 1
            print("nada aprovado pra fazer — use `ok <slug> <parte>` antes")
            return 1
        # MÚSICA PRIMEIRO: capa e clipe só depois da faixa aprovada (a duração
        # dela é que ancora o clipe, e ninguém quer 2h de vídeo pra faixa rejeitada)
        est_mus = estado["partes"]["musica"]["estado"]
        if "musica" in prontas:
            partes = ["musica"]
            if len(prontas) > 1:
                print("música primeiro — capa e clipe entram depois que você aprovar a faixa")
        elif est_mus != "pronto":
            print(f"a música está em '{est_mus}' — aprove a faixa antes "
                  f"(ou peça a parte explicitamente: `faz {slug} capa`)")
            return 1
        else:
            partes = prontas
    # PARTE JÁ PRONTA NÃO É ERRO — É NADA A FAZER. Com `--faixa-pronta`, a
    # música nasce `pronto`, e a fase `musica` do bot dispara `faz <slug>
    # musica` do mesmo jeito: a recusa saía sem RECIBO, o portão não achava
    # `musica: <arquivo>` e o fluxo morria com a faixa já no disco (MVD#157,
    # 2026-09-01). Sair 0 e imprimir o recibo é o que "já está feito" quer
    # dizer para quem lê a saída — e continua sem refazer nada.
    ja_prontas = [p for p in partes if estado["partes"][p]["estado"] == "pronto"]
    for p in ja_prontas:
        print(f"{p}: já está pronto — nada a fazer")
    partes = [p for p in partes if p not in ja_prontas]
    for p in partes:
        if estado["partes"][p]["estado"] not in ("aprovado", "erro"):
            print(f"{p}: estado '{estado['partes'][p]['estado']}' não permite faz "
                  f"(precisa aprovado ou erro)")
            return 1
    if not partes:
        return _recibo(slug, estado, w)
    if motor_override:   # o override vale de verdade: persiste no contrato
        (w / "plano.json").write_text(json.dumps(plano, ensure_ascii=False, indent=2),
                                      encoding="utf-8")
    try:
        est = estimar_partes(plano, reg, partes)
    except KeyError as e:
        print(f"erro: {e}")
        return 1
    print("custo estimado:")
    for p in partes:
        print(f"  {p:8s} US$ {est[p]:.4f}  ({plano[p]['motor']})")
    print(f"  total    US$ {sum(est.values()):.4f}")
    if not sim and input("confirmar? [s/N] ").strip().lower() != "s":
        print("cancelado")
        return 0
    houve_erro = houve_teto = False
    for p in partes:
        prov, modelo = resolver_motor(reg, plano[p]["motor"])
        ok, motivo = prov.disponivel()
        reserva = _reserva_do_clipe(p, plano, reg)
        if not ok and not reserva:
            transicao(estado, p, "faz")
            transicao(estado, p, "erro", motor=plano[p]["motor"], msg=motivo)
            salvar_estado(w, estado)
            gravar_linha(outdir, linha_de(plano, estado))
            print(f"{p}: erro — {motivo}")
            houve_erro = True
            continue
        teto = estado.get("teto_usd")
        if teto is not None and estado["custo_total_usd"]["gasto"] + est[p] > teto:
            print(f"{p}: pulada — estouraria o teto de US$ {teto} "
                  f"(gasto {estado['custo_total_usd']['gasto']} + est {est[p]}). "
                  f"Retomar: musicavideo faz {slug} {p}")
            houve_teto = True
            continue
        if p == "clipe":     # a faixa aprovada manda na duração do clipe
            plano = _reajustar_pela_faixa(w, plano, estado)
        era_erro = estado["partes"][p]["estado"] == "erro"
        estado["partes"][p]["custo_estimado_usd"] = est[p]
        estado["custo_total_usd"]["estimado"] = round(sum(
            x["custo_estimado_usd"] for x in estado["partes"].values()), 4)
        transicao(estado, p, "faz")
        salvar_estado(w, estado)   # 'gerando' persistido ANTES de chamar a API
        marcar_gerando(w, p)
        try:
            pars = _params_de(plano, p)
            if era_erro:
                pars["retry"] = True   # provider pode reaproveitar geração já paga
            r = _gerar(p, plano, prov, modelo, pars, w, reg, reserva, "" if ok else motivo)
            if p == "clipe":
                r = _montar_com_a_faixa(w, r, plano)
            elif p == "capa":
                r = _compor_arte_da_capa(w, r, plano)
            evento = "pronto" if sem_revisao else "revisar"
            transicao(estado, p, evento, artefato=r.arquivo.name,
                      custo_real=r.custo_real, meta=r.meta)
            if sem_revisao:
                print(f"{p}: pronto → {r.arquivo.name} (US$ {r.custo_real:.4f})")
            else:
                print(f"{p}: aguardando sua revisão → {r.arquivo.name} "
                      f"(US$ {r.custo_real:.4f})")
                if p == "clipe":
                    try:
                        from src.revisao import folha_de_contato
                        print(f"  folha de contato: {folha_de_contato(w)}")
                    except Exception as err:
                        print(f"  (sem folha de contato: {err})")
                print(f"  revise com: musicavideo revisa {slug} {p}")
        except ProviderError as e:
            transicao(estado, p, "erro", motor=plano[p]["motor"], msg=str(e))
            print(f"{p}: erro — {e}")
            houve_erro = True
        except Exception as e:   # adapter mal-comportado não derruba a corrida (spec §10)
            msg = f"{type(e).__name__}: {e}"
            transicao(estado, p, "erro", motor=plano[p]["motor"], msg=msg)
            print(f"{p}: erro — {msg}")
            houve_erro = True
        finally:
            desmarcar_gerando(w, p)
        salvar_estado(w, estado)
        gravar_linha(outdir, linha_de(plano, estado))
    if all(x["estado"] == "pronto" for x in estado["partes"].values()):
        from src.entrega import entregar
        entregar(outdir, slug)
    _recibo(slug, estado, w)
    return 3 if houve_teto else (2 if houve_erro else 0)


def _recibo(slug: str, estado: dict, w: Path) -> int:
    """RECIBO em `campo: valor`: é o que o bot lê da saída da fase (o portão
    mostra, e a fase seguinte usa `{{anterior:slug}}`). Uma linha por parte que
    ficou pronta, com o caminho REAL do artefato — nome de arquivo é decisão do
    provider (`faixa-1.mp3`, não `faixa.mp3`), e adivinhar isso já entregou o
    arquivo errado antes.

    Devolve 0: quem imprime recibo tem o que mostrar, e isso é sucesso.
    """
    print(f"\nslug: {slug}")
    for p in PARTES:
        d = estado["partes"][p]
        if d["estado"] == "pronto" and d.get("artefato"):
            print(f"{p}: {w / d['artefato']}")
            # O Suno entrega DUAS faixas e as duas ficam no disco, pagas no
            # mesmo custo. O recibo declarava só a escolhida, e a outra nunca
            # era ouvida — nem no portao do bot, nem no `/dados` (MVD#96,
            # 2026-08-22). Campo PROPRIO (`musica_alt`) e nao uma segunda linha
            # `musica:`: quem le o recibo pega a ULTIMA ocorrencia do campo, e
            # repetir o nome trocaria a faixa escolhida pela alternativa.
            if p == "musica":
                for alt in sorted(w.glob("faixa-*.mp3")):
                    if alt.name != d["artefato"]:
                        print(f"musica_alt: {alt}")
    return 0


# ---------------------------------------------------------------- comandos CLI

def cmd_faz(args) -> int:
    import sys
    from src.main import out_dir
    from src.planner import _parse_opts, exigir_autorizacao_de_motor, PARTES as _P
    livres, opts = _parse_opts(args)
    if not livres:
        print("uso: faz <slug> [musica|capa|clipe] [--sim] [--telegram]", file=sys.stderr)
        return 1
    try:
        exigir_autorizacao_de_motor(opts)
    except ValueError as e:
        print(f"erro: {e}", file=sys.stderr)
        return 1
    partes = None
    if len(livres) > 1:
        if livres[1] not in _P:
            print(f"erro: parte inválida '{livres[1]}' (musica|capa|clipe)", file=sys.stderr)
            return 1
        partes = [livres[1]]
    return faz(out_dir(), livres[0], partes, sim=bool(opts.get("sim")),
               telegram=bool(opts.get("telegram")), motor_override=opts.get("motor"),
               sem_revisao=bool(opts.get("sem_revisao")),
               aprovar=bool(opts.get("aprovar")))


def cmd_pacote(args) -> int:
    """`pacote <slug>` — gera o PACOTE.md sob demanda, e imprime o recibo.

    A entrega já roda sozinha quando as três partes ficam `pronto` (no fim do
    `faz`). Este comando existe para a fase de ENTREGA do fluxo do bot ter o que
    invocar: até 2026-08-21 o prompt daquela fase mandava um agente chamar
    `entregar(outdir, slug)` em Python, porque não havia subcomando. Fase que
    precisa de um agente para chamar uma função é fase sem CLI.
    """
    import sys
    from src.main import out_dir
    from src.planner import _parse_opts
    from src.entrega import entregar
    livres, _ = _parse_opts(args)
    if not livres:
        print("uso: pacote <slug>", file=sys.stderr)
        return 1
    slug = livres[0]
    try:
        alvo = entregar(out_dir(), slug)
    except FileNotFoundError as e:
        print(f"erro: {e}", file=sys.stderr)
        return 1
    print(f"\nslug: {slug}")
    print(f"pacote: {alvo}")
    return 0


def cmd_custo(args) -> int:
    import sys
    from src.main import out_dir
    from src.custo import relatorio
    if not args:
        print("uso: custo <slug>", file=sys.stderr)
        return 1
    w = out_dir() / args[0]
    if not (w / "estado.json").exists():
        print(f"erro: slug '{args[0]}' não encontrado em {out_dir()}", file=sys.stderr)
        return 1
    print(relatorio(carregar_estado(w)))
    return 0


def cmd_monta(args) -> int:
    """Casa um clipe já gerado com a faixa já gerada (sem gastar nada)."""
    import sys
    from src.main import out_dir
    from src.planner import _parse_opts
    from src.montagem import montar, MontagemError
    livres, opts = _parse_opts(args)
    if not livres:
        print("uso: monta <slug> [--completo]   (--completo repete o vídeo até a música acabar)",
              file=sys.stderr)
        return 1
    w = out_dir() / livres[0]
    from src.montagem import faixas_existentes, montar_todas
    faixas, clipe = faixas_existentes(w), w / "clipe.mp4"
    bruto = w / "raw" / "clipe-sem-musica.mp4"
    if not faixas or not (clipe.exists() or bruto.exists()):
        faltam = [n for n, ok in (("a faixa", bool(faixas)),
                                  ("o clipe", clipe.exists() or bruto.exists())) if not ok]
        print(f"erro: falta {', '.join(faltam)} em {w}", file=sys.stderr)
        return 1
    if not bruto.exists():
        clipe.replace(bruto)
    try:
        estado = carregar_estado(w)
        aprovada = estado["partes"]["musica"].get("artefato")
    except (OSError, ValueError, KeyError):
        aprovada = None
    try:
        meta = montar_todas(w, bruto, cobrir_musica=bool(opts.get("completo")),
                            aprovada=aprovada)
    except MontagemError as err:
        print(f"erro: {err}", file=sys.stderr)
        return 1
    for faixa, versao in meta["versoes"].items():
        print(f"  {faixa} -> {versao}")
    print(f"clipe montado com a música ({meta['duracao_final_s']}s"
          f"{', vídeo em loop' if meta['video_em_loop'] else ''}); "
          f"clipe.mp4 = {meta.get('faixa_principal', 'faixa.mp3')}")
    return 0


# ---------------------------------------------------------------- portão de artefato

def _alvo_revisao(args, uso):
    """Valida <slug> <parte> e devolve (outdir, slug, parte, opts)."""
    import sys
    from src.main import out_dir
    from src.planner import _parse_opts
    livres, opts = _parse_opts(args)
    if len(livres) < 2 or livres[1] not in PARTES:
        print(f"uso: {uso}", file=sys.stderr)
        return None
    w = out_dir() / livres[0]
    if not (w / "estado.json").exists():
        print(f"erro: slug '{livres[0]}' não encontrado em {out_dir()}", file=sys.stderr)
        return None
    return out_dir(), livres[0], livres[1], opts


def cmd_revisa(args) -> int:
    """Mostra o que está parado no portão esperando você."""
    import sys
    from src.main import out_dir
    from src.planner import _parse_opts
    from src.revisao import o_que_revisar
    livres, _ = _parse_opts(args)
    if not livres:
        print("uso: revisa <slug> [musica|capa|clipe]", file=sys.stderr)
        return 1
    w = out_dir() / livres[0]
    if not (w / "estado.json").exists():
        print(f"erro: slug '{livres[0]}' não encontrado", file=sys.stderr)
        return 1
    estado = carregar_estado(w)
    itens = o_que_revisar(w, estado)
    if len(livres) > 1:
        itens = [i for i in itens if i["parte"] == livres[1]]
    if not itens:
        print("nada esperando revisão neste slug.")
        return 0
    for i in itens:
        print(f"\n## {i['parte']} — US$ {i['custo']:.4f}")
        print(f"   arquivo: {w / (i['artefato'] or '?')}")
        for o in i["opcoes"]:
            print(f"   opção:   {w / o}")
        for x in i["extra"]:
            print(f"   {x}")
        print(f"   aprovar:  musicavideo aprova  {livres[0]} {i['parte']}"
              + ("  [--faixa N]" if i["parte"] == "musica" else ""))
        print(f"   reprovar: musicavideo reprova {livres[0]} {i['parte']}"
              + ("  4,17,23" if i["parte"] == "clipe" else ""))
    return 0


def cmd_aprova(args) -> int:
    import sys
    from src.estado import TransicaoInvalida
    alvo = _alvo_revisao(args, "aprova <slug> <parte> [--faixa N]")
    if alvo is None:
        return 1
    outdir, slug, parte, opts = alvo
    w = outdir / slug
    plano = json.loads((w / "plano.json").read_text(encoding="utf-8"))
    estado = carregar_estado(w)
    if parte == "musica" and opts.get("faixa"):
        escolhida = w / f"faixa-{int(opts['faixa'])}.mp3"
        if not escolhida.exists():
            print(f"erro: {escolhida.name} não existe", file=sys.stderr)
            return 1
        estado["partes"]["musica"]["artefato"] = escolhida.name
        estado["partes"]["musica"]["meta"]["escolhida"] = escolhida.name
        versao = w / f"clipe-{int(opts['faixa'])}.mp4"
        if versao.exists():          # o clipe dessa faixa já existe: só reaponta
            from src.montagem import apontar_clipe
            apontar_clipe(w, versao)
            print(f"clipe.mp4 agora é o {versao.name} (sem re-render, sem custo)")
    try:
        transicao(estado, parte, "aprova")
    except TransicaoInvalida as e:
        print(f"erro: {e}", file=sys.stderr)
        return 1
    salvar_estado(w, estado)
    gravar_linha(outdir, linha_de(plano, estado))
    art = estado["partes"][parte]["artefato"]
    print(f"{parte} aprovado → {art}")
    if all(estado["partes"][p]["estado"] == "pronto" for p in PARTES):
        from src.entrega import entregar
        entregar(outdir, slug)
    elif parte == "musica":
        print(f"agora vão capa e clipe: musicavideo faz {slug}")
    return 0


def cmd_reprova(args) -> int:
    """Reprova o artefato: apaga o que não serviu e devolve a parte pra fila do `faz`."""
    import sys
    from src.estado import TransicaoInvalida
    from src.revisao import descartar_shots, parse_numeros
    alvo = _alvo_revisao(args, 'reprova <slug> <parte> ["4,17,23" só no clipe]')
    if alvo is None:
        return 1
    outdir, slug, parte, opts = alvo
    from src.planner import _parse_opts
    livres, _ = _parse_opts(args)
    w = outdir / slug
    plano = json.loads((w / "plano.json").read_text(encoding="utf-8"))
    estado = carregar_estado(w)
    if parte == "clipe" and len(livres) > 2:
        nums = parse_numeros(livres[2])
        apagados = descartar_shots(w, nums)
        print(f"shots descartados: {apagados or 'nenhum (números não existem)'}")
        (w / "clipe.mp4").unlink(missing_ok=True)
        (w / "raw" / "clipe-sem-musica.mp4").unlink(missing_ok=True)
    else:
        art = estado["partes"][parte]["artefato"]
        if art:
            (w / art).unlink(missing_ok=True)
        if parte == "clipe":     # reprovou o clipe todo: fora com os shots
            for s_ in (w / "raw").glob("shot-*.mp4"):
                s_.unlink()
            for v in w.glob("clipe-*.mp4"):
                v.unlink()
            (w / "raw" / "clipe-sem-musica.mp4").unlink(missing_ok=True)
        if parte == "musica":    # nova geração custa: avisa
            for f in w.glob("faixa-*.mp3"):
                f.unlink()
            for v in list(w.glob("clipe-*.mp4")) + [w / "clipe.mp4"]:
                v.unlink(missing_ok=True)      # carregam o áudio reprovado
            print("as faixas foram descartadas — o próximo `faz` gera de novo (~US$ 0,08)")
    try:
        transicao(estado, parte, "reprova")
    except TransicaoInvalida as e:
        print(f"erro: {e}", file=sys.stderr)
        return 1
    salvar_estado(w, estado)
    gravar_linha(outdir, linha_de(plano, estado))
    print(f"{parte} reprovado — regenere com: musicavideo faz {slug} {parte}")
    return 0
