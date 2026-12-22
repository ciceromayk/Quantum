"""Orquestrador: coordena o grupo de agentes.

Fluxo:  Ingestão → Agentes de disciplina (layout, estrutural, elétrica, hidráulica, acabamentos)
        → Auditor → Orçamentista (opcional) → Relatório
"""

from __future__ import annotations

from pathlib import Path

from .agentes import AgenteAcabamentos, AgenteAuditor, AgenteDisciplina, AgenteOrcamentista, AgentePaineis
from .ingestao import FATOR_POR_NOME, ErroIngestao, carregar
from .modelos import Desenho, Pendencia, Relatorio, Severidade
from .regras import carregar_regras


def _alturas_dos_cortes(cortes) -> tuple[dict[str, float], list]:
    """Altura por nome de ambiente. Se o mesmo ambiente aparece com alturas diferentes, não escolhe."""
    from .cortes import ler_alturas_corte

    vistos: dict[str, set[float]] = {}
    sem_nome: list[float] = []
    recusados: list[Pendencia] = []
    for c in cortes:
        c = c if isinstance(c, dict) else {"caminho": c}
        try:
            lidas = ler_alturas_corte(c["caminho"], fator_m=FATOR_POR_NOME.get(c.get("unidade") or ""))
        except (ErroIngestao, ValueError) as exc:  # um corte ruim não derruba a análise da planta
            recusados.append(Pendencia(
                "acabamentos", Severidade.BLOQUEANTE,
                f"Corte {c.get('nome') or Path(c['caminho']).name} não foi lido: {exc}",
                acao_sugerida="Na lista de cortes do pavimento, informe a unidade do corte (ou envie outro arquivo) e use Reprocessar.",
            ))
            continue
        for a in lidas:
            vistos.setdefault(a.ambiente, set()).add(a.altura_m)
        sem_nome += list(getattr(ler_alturas_corte, "sem_nome", []))
    alturas = {k: next(iter(v)) for k, v in vistos.items() if len(v) == 1}
    pend = recusados + [
        Pendencia("acabamentos", Severidade.ALERTA,
                  f"{k}: alturas diferentes nos cortes ({', '.join(f'{x:.2f}' for x in sorted(v))} m). Nenhuma foi usada.",
                  acao_sugerida="Informe a altura correta desse ambiente.")
        for k, v in vistos.items() if len(v) > 1
    ]
    if alturas:
        lidas = ", ".join(f"{k} ({v:.2f} m)".replace(f"{v:.2f}", f"{v:.2f}".replace(".", ",")) for k, v in sorted(alturas.items())[:12])
        pend.append(Pendencia(
            "acabamentos", Severidade.INFO,
            f"Alturas lidas no(s) corte(s) para {len(alturas)} ambiente(s): {lidas}.",
            acao_sugerida="Os ambientes com outro nome ficam sem altura: informe em Parâmetros ou use o mesmo nome no corte.",
        ))
    if sem_nome:
        faixas = ", ".join(f"{h:.2f}".replace(".", ",") + " m" for h in sorted({round(h, 2) for h in sem_nome})[:8])
        pend.append(Pendencia(
            "acabamentos", Severidade.ALERTA,
            f"{len(sem_nome)} trecho(s) de revestimento no corte sem nome de ambiente dentro da faixa "
            f"(alturas {faixas}). Nenhuma altura foi aproveitada deles.",
            acao_sugerida="Escreva o nome do ambiente dentro do trecho cortado, ou informe a altura em Parâmetros "
                          "(altura_parede_<código>).",
        ))
    return alturas, pend


def _paredes_pelo_eixo(rel: Relatorio, desenho: Desenho, medidas: dict) -> None:
    """Troca a soma de linhas de alvenaria e drywall pelo comprimento do EIXO das paredes.

    Em planta, cada parede tem de duas a seis linhas (faces, chapas, reboco); somá-las multiplica o
    comprimento. O material vem da camada (lido, não inferido). Desenho com parede em linha simples
    não tem eixo a calcular: fica a soma das linhas, com a observação da regra."""
    if not desenho.fator_m:
        return
    por_codigo = {i.codigo: i for i in rel.itens}
    camadas = {cod: {e.camada for e in medidas.get(cod, [])} for cod in ("ARQ-PAREDES", "ARQ-DRYWALL")}
    if not any(camadas.values()):
        return
    from .planta_falada import PADRAO, detectar_paredes, linhas_sem_eixo

    camadas["ARQ-PAREDES"] |= set(PADRAO["camadas_alvenaria"])
    camadas["ARQ-DRYWALL"] |= set(PADRAO["camadas_drywall"])
    paredes, _ = detectar_paredes(desenho.arquivo, {
        "camadas_alvenaria": sorted(camadas["ARQ-PAREDES"]), "camadas_drywall": sorted(camadas["ARQ-DRYWALL"]),
    }, desenho=desenho)
    for cod, material, nome in (("ARQ-PAREDES", "alvenaria", "alvenaria"), ("ARQ-DRYWALL", "drywall", "drywall")):
        item = por_codigo.get(cod)
        minhas = [p for p in paredes if p.material == material]
        if item is None or not minhas:
            continue
        item.quantidade = sum(p.comprimento_m for p in minhas)
        item.descricao = f"Comprimento de paredes de {nome} (eixo)"
        item.observacao = (f"Medido no eixo de {len(minhas)} trecho(s) de parede, entre as duas faces; linhas repetidas não "
                           "contam. Material lido da camada. Parede desenhada com uma linha só não entra. Confira na aba Planta.")
        fora, total = linhas_sem_eixo(desenho.modelspace, camadas[cod], minhas, desenho.fator_m)
        if fora >= 0.5:
            rel.pendencias.append(Pendencia(
                "Arquitetura / Layout", Severidade.ALERTA,
                f"{cod}: {fora:.1f} m de linhas de {nome} ({fora / total:.0%} das linhas da camada) ficaram longe de qualquer eixo "
                "reconhecido. Pode ser parede não medida ou só detalhe do desenho.".replace(".", ",", 1),
                acao_sugerida="Na aba Planta, compare os eixos da planta falada com as paredes; o comprimento pode estar a menor.",
            ))
        medidas.pop(cod)  # as linhas da camada não entram mais na soma: não há duplicata a apontar
        area = por_codigo.get(f"{cod}-AREA")
        pe = rel.parametros.get("pe_direito")
        if area is not None and isinstance(pe, (int, float)):
            baixas = [p for p in minhas if p.altura_texto is not None]
            area.quantidade = sum(p.comprimento_m * (p.altura_texto if p.altura_texto is not None else pe) for p in minhas)
            area.observacao = f"Eixo × pé-direito ({pe} m, informado pelo usuário), sem descontar vãos."
            if baixas:
                area.observacao += f" {len(baixas)} parede(s) baixa(s) com a altura escrita no desenho (mureta, peitoril)."


def analisar(
    arquivo: str | Path,
    *,
    regras: str | Path | None = None,
    unidade: str | None = None,
    parametros: dict[str, float | str] | None = None,
    tabela_precos: str | Path | None = None,
    bdi: float | None = None,
    disciplinas: list[str] | None = None,
    cortes: list[str | Path | dict] | None = None,  # caminho, ou {"caminho", "nome", "unidade"}
) -> Relatorio:
    parametros = dict(parametros or {})
    # dados do pavimento vindos do app (não são medidas): nome e repetições
    nome_pav = str(parametros.pop("_pavimento", "") or "PAVIMENTO TIPO")
    rep_pav = parametros.pop("_repeticoes", None)
    rep = max(1, int(rep_pav)) if isinstance(rep_pav, (int, float)) else 1
    if rep > 1:
        nome_pav += f" [x{rep}]"
    r = carregar_regras(regras)
    desenho = carregar(arquivo, unidade=unidade)
    rel = Relatorio(desenho=desenho, parametros=parametros, bdi=bdi, repeticoes=rep)

    usadas: set[str] = set()
    medidas: dict = {}
    rotuladas: set[str] = set()
    for regra_disc in r.disciplinas:
        if disciplinas and regra_disc.chave not in disciplinas:
            continue
        res = AgenteDisciplina(regra_disc, parametros).executar(desenho)
        rel.itens += res.itens
        rel.pendencias += res.pendencias
        usadas |= res.camadas_usadas
        medidas.update(res.handles_medidos)
        rotuladas |= {i.codigo for i in regra_disc.itens if i.rotular_por_texto}

    if not disciplinas or "acabamentos" in disciplinas:
        alturas, pend_cortes = _alturas_dos_cortes(cortes or [])
        itens_ac, pend_ac, resumo_ac = AgenteAcabamentos(r.acabamentos, parametros, alturas, len(cortes or [])).executar(desenho)
        if resumo_ac:
            pend_ac += pend_cortes
            resumo_ac["alturas_corte"] = alturas
        rel.itens += itens_ac
        rel.pendencias += pend_ac
        rel.acabamentos = resumo_ac

    if not disciplinas or "paredes" in disciplinas:
        itens_p, pend_p, resumo_p = AgentePaineis(r.paineis, parametros, nome_pav, rep).executar(desenho)
        rel.itens += itens_p
        rel.pendencias += pend_p
        rel.paineis = resumo_p

    _paredes_pelo_eixo(rel, desenho, medidas)

    pend, nao_class = AgenteAuditor(r).auditar(desenho, usadas, medidas, rotuladas)
    rel.pendencias = pend + rel.pendencias
    if getattr(desenho, "ignoradas_layout", 0):
        rel.pendencias.append(Pendencia(
            "auditoria", Severidade.INFO,
            f"Lido só o Model: {desenho.ignoradas_layout} entidade(s) das pranchas (layouts) foram ignoradas.",
        ))
    rel.camadas_nao_classificadas = nao_class

    for i in rel.itens:
        if i.quantidade is None:
            continue
        if i.disciplina == "paredes":  # a planilha padrão já multiplica pela coluna REP
            i.quantidade_total, i.quantidade = i.quantidade, i.quantidade / rep
        else:
            i.quantidade_total = i.quantidade * rep

    if tabela_precos:
        orc, pend_orc = AgenteOrcamentista(tabela_precos).orcar(rel.itens)
        rel.orcamento = orc
        rel.pendencias += pend_orc
    return rel
