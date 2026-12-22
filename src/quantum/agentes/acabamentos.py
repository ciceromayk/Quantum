"""Agente de acabamentos: piso, parede e teto por ambiente, lidos da planta de acabamentos.

Fontes, todas do próprio desenho:
- Quadro de acabamentos: textos "ESPECIFICAÇÃO - PISO/PAREDE/TETO/RODAPÉ" com a lista de
  códigos (01, 02...) e descrições ao lado.
- Etiqueta de cada ambiente: bloco com 3 atributos de 2 dígitos. A posição de cada número
  (regras: acabamentos.etiqueta) diz se é piso, parede ou teto.
- Rótulo do ambiente: nome + área declarada ("SUÍTE CASAL 11,05 m2").
- Contorno do ambiente: polilinha fechada que contém o rótulo e cuja área bate com a
  declarada; sem ela, o contorno é detectado pela geometria (ver `quantum.ambientes`). Sem
  contorno, piso e teto usam a área declarada e a parede fica pendente.

Alturas de revestimento de parede NÃO são presumidas. Vêm de parâmetros
`altura_parede_<código>` (metros, ou "teto" para usar o pé-direito) ou, no futuro, dos cortes.
"""

from __future__ import annotations

import math
import re
import unicodedata
from dataclasses import dataclass, field

from .. import ambientes as detector
from ..geometria import ponto_no_poligono
from ..ingestao import ler_rotulo
from ..modelos import Desenho, Entidade, ItemQuantitativo, Pendencia, Severidade

DISC = "acabamentos"
TIPOS = ("piso", "parede", "teto", "rodape")
NOME_TIPO = {"piso": "Piso", "parede": "Parede", "teto": "Teto", "rodape": "Rodapé"}
RX_CODIGO = re.compile(r"\d{2}")
LIMITE_VAO_M2 = 2.0  # vão de porta/janela só é descontado se a área passar disso

AVISO_ALTURAS = (
    "Alturas de revestimento de parede tiradas de cortes valem só para os ambientes que aparecem "
    "cortados e precisam de conferência. Ambientes fora dos cortes ficam como pendência até a "
    "altura ser informada. A opção 'pé-direito − laje' usa o pé-direito descontada a espessura da laje. "
    "Vãos de porta e janela só são descontados quando a área do vão passa de 2 m². Nenhuma perda é aplicada."
)


@dataclass
class Ambiente:
    nome: str
    area_rotulo: float
    ponto: tuple[float, float]
    handle: str
    codigos: dict[str, str] = field(default_factory=dict)  # tipo -> código
    etiqueta_handle: str | None = None
    contorno: list[tuple[float, float]] | None = None
    contorno_handle: str | None = None
    contorno_origem: str | None = None  # "polilinha", "paredes", "divisao" ou "proposta"
    trechos_parede: list[list[tuple[float, float]]] = field(default_factory=list)  # só onde há parede
    area_contorno_m2: float | None = None
    perimetro_m: float | None = None


def _chave(nome: str) -> str:
    """Nome comparável: sem acento, sem ponto, maiúsculo e com um espaço só."""
    nome = unicodedata.normalize("NFKD", str(nome))
    nome = "".join(c for c in nome if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", nome.replace(".", " ")).strip().upper()


def _partes(nome: str) -> list[str]:
    """Pedaços do nome, separados por barra: "COZ. / SERV." vira ["COZ", "SERV"].

    Só a barra separa: espaço não, senão "SUÍTE CASAL" casaria com "SUÍTE REV.".
    """
    return [t for t in (x.strip() for x in _chave(nome).split("/")) if t]


def _mesmo_pedaco(a: str, b: str) -> bool:
    """Dois pedaços de nome falam do mesmo ambiente (um é abreviação do outro)."""
    if a == b:
        return True
    curto, longo = sorted((a, b), key=len)
    return len(curto) >= 3 and longo.startswith(curto)


def _m(v: float) -> str:
    return f"{v:.2f}".replace(".", ",") + " m"


def _m2(v: float) -> str:
    return f"{v:.2f}".replace(".", ",") + " m²"


def _perimetro(pts: list[tuple[float, float]]) -> float:
    return sum(math.dist(pts[i], pts[i + 1]) for i in range(len(pts) - 1))


class AgenteAcabamentos:
    def __init__(self, config: dict, parametros: dict | None = None, alturas_corte: dict[str, float] | None = None,
                 cortes_enviados: int = 0):
        self.cfg = config or {}
        self.par = parametros or {}
        self.cortes_enviados = cortes_enviados
        self.vaos: list[detector.Vao] = []
        self.alturas_parede: list[dict] = []  # altura usada e área por ambiente, para conferência
        self._f = 1.0
        # nome do ambiente (normalizado) -> (altura em m lida no corte, nome como está no corte).
        # Dois nomes do corte podem virar a mesma chave ("COZ." e "COZ"): se as alturas divergem,
        # nenhuma é usada, porque não dá para saber qual é a do ambiente.
        juntos: dict[str, list[tuple[float, str]]] = {}
        for k, v in (alturas_corte or {}).items():
            juntos.setdefault(_chave(k), []).append((v, k))
        uma_altura = lambda v: len({round(h, 3) for h, _ in v}) == 1
        self.lidas_corte = {c: sorted(v) for c, v in juntos.items()}  # tudo, inclusive o que conflita
        self.alturas_corte = {c: sorted(v)[0] for c, v in juntos.items() if uma_altura(v)}
        self.conflitos = {c: sorted(v) for c, v in juntos.items() if not uma_altura(v)}
        self.aproximados: dict[str, str] = {}  # ambiente da planta -> nome do corte usado
        self.posicoes: dict[str, str] = self.cfg.get("etiqueta") or {}
        self.dist_max_m = float(self.cfg.get("distancia_max_etiqueta_m", 1.0))
        self.tol_area = float(self.cfg.get("tolerancia_area_contorno", 0.05))
        self.cabecalhos = {k: re.compile(v, re.IGNORECASE) for k, v in (self.cfg.get("cabecalhos") or {}).items()}
        self.grupos: list[dict] = []

    # ------------------------------------------------------------------ leitura
    def ler_quadro(self, d: Desenho, f: float) -> dict[str, dict[str, str]]:
        """Catálogo {tipo: {código: descrição}} lido dos textos do quadro."""
        textos = [e for e in d.entidades if e.tipo in ("TEXT", "MTEXT") and e.texto and e.insercao]
        cab = [(t, e) for e in textos for t, rx in self.cabecalhos.items() if rx.search(e.texto)]
        codigos = [e for e in textos if RX_CODIGO.fullmatch(e.texto.strip())]
        tol_y, max_dx, max_dy = 0.12 / f, 8.0 / f, 8.0 / f
        cat: dict[str, dict[str, str]] = {t: {} for t in TIPOS}
        for c in codigos:
            cx, cy = c.insercao
            cand = [
                (h.insercao[1] - cy, t)
                for t, h in cab
                if 0 < h.insercao[1] - cy <= max_dy and 0 <= h.insercao[0] - cx <= max_dx
            ]
            if not cand:
                continue
            tipo = min(cand)[1]
            desc = [
                e for e in textos
                if e is not c and 0 < e.insercao[0] - cx <= 1.0 / f and abs(e.insercao[1] - cy) <= tol_y
                and not RX_CODIGO.fullmatch(e.texto.strip())
            ]
            if desc:
                cat[tipo].setdefault(c.texto.strip(), min(desc, key=lambda e: e.insercao[0]).texto)
        return {t: v for t, v in cat.items() if v}

    def _etiqueta(self, e: Entidade) -> dict[str, str] | None:
        at = [a for a in e.atributos if RX_CODIGO.fullmatch(a[0])]
        if len(at) != 3 or len(e.atributos) != 3 or not self.posicoes:
            return None
        xs = [a[1] for a in at]
        ys = [a[2] for a in at]
        mx, my = (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2
        if max(xs) - min(xs) <= 0 or max(ys) - min(ys) <= 0:
            return None
        out = {}
        for txt, x, y in at:
            pos = ("sup" if y > my else "inf") + ("_esq" if x < mx else "_dir")
            tipo = self.posicoes.get(pos)
            if tipo:
                out[tipo] = txt
        return out or None

    # ------------------------------------------------------------------ execução
    def executar(self, d: Desenho) -> tuple[list[ItemQuantitativo], list[Pendencia], dict]:
        itens: list[ItemQuantitativo] = []
        pend: list[Pendencia] = []
        if not self.posicoes:
            return itens, pend, {}
        f = d.fator_m
        etiquetas = [(e, cod) for e in d.entidades if e.tipo == "INSERT" and (cod := self._etiqueta(e))]
        if not etiquetas:
            return itens, pend, {}  # desenho sem planta de acabamentos: o agente não se aplica
        if not f:
            pend.append(Pendencia(DISC, Severidade.BLOQUEANTE, "Acabamentos não calculados: unidade do desenho desconhecida.",
                                  acao_sugerida="Informe a unidade do desenho."))
            return itens, pend, {}

        catalogo = self.ler_quadro(d, f)
        ambientes: list[Ambiente] = []
        for e in d.entidades:
            if e.area_rotulo is None or not e.ponto_texto:
                continue
            nome = e.texto if e.tipo == "INSERT" else (ler_rotulo([e.texto or ""]) or (e.texto, 0))[0]
            ambientes.append(Ambiente(nome=nome or "?", area_rotulo=e.area_rotulo, ponto=e.ponto_texto, handle=e.handle))

        # Associação etiqueta -> ambiente: pares mais próximos primeiro, cada um usado uma vez.
        pares = sorted(
            (math.dist(a.ponto, (et.atributos[0][1], et.atributos[0][2])) * f, i, j)
            for i, a in enumerate(ambientes) for j, (et, _) in enumerate(etiquetas)
        )
        usados_a, usados_e = set(), set()
        for dist, i, j in pares:
            if dist > self.dist_max_m:
                break
            if i in usados_a or j in usados_e:
                continue
            usados_a.add(i)
            usados_e.add(j)
            ambientes[i].codigos = dict(etiquetas[j][1])
            ambientes[i].etiqueta_handle = etiquetas[j][0].handle

        sem = [a for a in ambientes if not a.codigos]
        if sem:
            pend.append(Pendencia(
                DISC, Severidade.ALERTA,
                f"{len(sem)} ambiente(s) sem etiqueta de acabamento: " + ", ".join(f"{a.nome} ({_m2(a.area_rotulo)})" for a in sem[:10]),
                handles=[a.handle for a in sem],
                acao_sugerida="Coloque a etiqueta no projeto ou confirme que o ambiente não recebe acabamento.",
            ))
        orfas = [etiquetas[j][0] for j in range(len(etiquetas)) if j not in usados_e]
        if orfas:
            pend.append(Pendencia(DISC, Severidade.ALERTA, f"{len(orfas)} etiqueta(s) de acabamento sem rótulo de ambiente próximo.",
                                  handles=[e.handle for e in orfas]))

        self._contornos(d, ambientes, f)
        self._pendencias_contorno(ambientes, pend)
        self._f = f
        msp = getattr(d, "modelspace", None)
        if msp is not None and self.cfg.get("deteccao") is not False:
            self.vaos = detector.listar_vaos(msp, self.cfg.get("deteccao") or {})

        fora = sorted({(t, c) for a in ambientes for t, c in a.codigos.items() if c not in catalogo.get(t, {})})
        if fora:
            pend.append(Pendencia(DISC, Severidade.ALERTA,
                                  "Código(s) nas etiquetas que não estão no quadro de acabamentos: " + ", ".join(f"{NOME_TIPO[t]} {c}" for t, c in fora),
                                  acao_sugerida="Confira o quadro de acabamentos do projeto."))

        # só para polilinha do usuário: no contorno detectado a diferença é esperada (a linha segue
        # reta nas esquadrias, sem entrar nos batentes e requadros)
        dif = [a for a in ambientes if a.contorno_origem == "polilinha"
               and a.area_contorno_m2 is not None and abs(a.area_contorno_m2 - a.area_rotulo) > 0.01 * a.area_rotulo]
        if dif:
            pend.append(Pendencia(
                DISC, Severidade.ALERTA,
                "Contorno com área diferente do rótulo (mais de 1%): "
                + ", ".join(f"{a.nome} ({_m2(a.area_contorno_m2)} × {_m2(a.area_rotulo)})" for a in dif[:10]),
                handles=[a.contorno_handle for a in dif if a.contorno_handle],
                acao_sugerida="Confira se a polilinha é mesmo o contorno do ambiente.",
            ))
        for tipo in ("piso", "teto"):
            itens += self._areas(tipo, ambientes, catalogo)
        itens += self._paredes(ambientes, catalogo, pend)

        for achados in self.conflitos.values():
            nomes = ", ".join(f"{bruto} ({_m(h)})" for h, bruto in achados)
            pend.append(Pendencia(
                DISC, Severidade.ALERTA,
                f"Nomes de corte equivalentes com alturas diferentes: {nomes}. Nenhuma foi usada.",
                acao_sugerida="Use o mesmo nome e a mesma altura no corte, ou informe a altura em Parâmetros.",
            ))
        if self.aproximados:
            pares = ", ".join(f"{amb} ← {corte}" for amb, corte in sorted(self.aproximados.items())[:10])
            pend.append(Pendencia(
                DISC, Severidade.ALERTA,
                f"Altura de corte aplicada por nome parecido em {len(self.aproximados)} ambiente(s): {pares}.",
                acao_sugerida="Confira se é o mesmo ambiente; se não for, informe a altura em Parâmetros.",
            ))
        pend.append(Pendencia(DISC, Severidade.INFO, AVISO_ALTURAS))
        if "rodape" not in self.posicoes.values():
            pend.append(Pendencia(DISC, Severidade.INFO, "Rodapé não consta na etiqueta dos ambientes e não foi quantificado."))

        resumo = {
            "catalogo": catalogo,
            "fator_m": f,
            "codigos_parede": sorted({a.codigos["parede"] for a in ambientes if "parede" in a.codigos}),
            "aviso_alturas": AVISO_ALTURAS,
            "pe_menos_laje": self._pe_menos_laje(),
            "limite_vao_m2": LIMITE_VAO_M2,
            "alturas_parede": self.alturas_parede,
            "vaos": self._resumo_vaos(),
            "grupos_integrados": self.grupos,
            "ambientes": [
                {
                    "nome": a.nome, "area_rotulo": a.area_rotulo, "codigos": a.codigos,
                    "area_contorno_m2": a.area_contorno_m2, "perimetro_m": a.perimetro_m,
                    "contorno": a.contorno, "contorno_origem": a.contorno_origem, "handle": a.handle, "contorno_handle": a.contorno_handle,
                    "trechos_parede": a.trechos_parede,
                }
                for a in ambientes
            ],
        }
        return itens, pend, resumo

    def _contornos(self, d: Desenho, ambientes: list[Ambiente], f: float) -> None:
        fechadas = [e for e in d.entidades if e.fechada and e.area > 0 and len(e.pontos) >= 4]
        for a in ambientes:
            cand = [e for e in fechadas if ponto_no_poligono(a.ponto, e.pontos)]
            ok = [e for e in cand if abs(e.area * f * f - a.area_rotulo) <= self.tol_area * a.area_rotulo]
            if ok:
                e = min(ok, key=lambda x: abs(x.area * f * f - a.area_rotulo))
                a.contorno, a.contorno_handle = e.pontos, e.handle
                a.contorno_origem = "polilinha"
                a.area_contorno_m2 = e.area * f * f
                a.perimetro_m = _perimetro(e.pontos) * f
                a.trechos_parede = [list(e.pontos)]  # polilinha do usuário: todo o contorno conta como parede
        # Sem polilinha: detecta o ambiente pelas paredes, esquadrias e linhas de divisão.
        falta = [a for a in ambientes if a.contorno is None]
        msp = getattr(d, "modelspace", None)
        cfg = self.cfg.get("deteccao")
        if not falta or msp is None or cfg is False:
            return
        cfg = {**(cfg or {}), "tolerancia_area": self.tol_area}
        achados, grupos = detector.detectar(msp, [(a.nome, a.area_rotulo, a.ponto) for a in falta], f, cfg)
        for i, c in achados.items():
            a = falta[i]
            a.contorno, a.contorno_origem = c.pontos, c.origem
            a.area_contorno_m2 = c.area * f * f
            a.perimetro_m = c.perimetro_parede * f  # só onde há parede: divisas abertas não contam
            a.trechos_parede = c.trechos_parede
        self.grupos = [
            {"ambientes": [falta[i].nome for i in g.rotulos], "handles": [falta[i].handle for i in g.rotulos], "area_m2": g.contorno.area * f * f,
             "perimetro_m": g.contorno.perimetro_parede * f, "contorno": g.contorno.pontos}
            for g in grupos
        ]

    def _pendencias_contorno(self, ambientes: list[Ambiente], pend: list[Pendencia]) -> None:
        def lista(xs):
            return ", ".join(f"{a.nome} ({_m2(a.area_rotulo)})" for a in xs[:12]) + ("…" if len(xs) > 12 else "")

        det = [a for a in ambientes if a.contorno_origem in ("paredes", "divisao")]
        if det:
            pend.append(Pendencia(
                DISC, Severidade.INFO,
                f"{len(det)} contorno(s) detectado(s) pela geometria (paredes, esquadrias e linhas de projeção), "
                "aceitos só porque a área confere com o rótulo. A linha segue reta na face da parede, sem entrar "
                "nos batentes de porta e requadros de janela, então a área medida fica um pouco abaixo da do "
                "rótulo (cerca de 1%). Confira no DXF gerado.",
            ))
        prop = [a for a in ambientes if a.contorno_origem == "proposta"]
        if prop:
            pend.append(Pendencia(
                DISC, Severidade.ALERTA,
                f"Divisa proposta (sem parede nem linha no desenho) entre ambientes integrados: {lista(prop)}. "
                "A reta reparte a área na proporção dos rótulos e não entra na parede.",
                handles=[a.handle for a in prop],
                acao_sugerida="Confira a divisa na camada QTD-*-PROPOSTA do DXF gerado e ajuste se precisar.",
            ))
        for g in self.grupos:
            pend.append(Pendencia(
                DISC, Severidade.ALERTA,
                f"Ambientes integrados sem divisa no desenho: {', '.join(g['ambientes'])}. "
                f"O espaço inteiro tem {_m2(g['area_m2'])}, conferindo com a soma dos rótulos, mas a divisão entre eles não foi feita.",
                handles=g["handles"],
                acao_sugerida="Desenhe a linha de divisa (camada de projeção) ou informe a divisão. Piso e teto usam a área declarada.",
            ))
        no_grupo = {h for g in self.grupos for h in g["handles"]}
        sem = [a for a in ambientes if a.contorno is None and a.codigos and a.handle not in no_grupo]
        if sem:
            pend.append(Pendencia(
                DISC, Severidade.ALERTA,
                f"{len(sem)} ambiente(s) sem contorno reconhecido: {lista(sem)}. Piso e teto usam a área declarada; parede não medida.",
                handles=[a.handle for a in sem],
                acao_sugerida="Confira se as paredes fecham o ambiente e se a área do rótulo está certa.",
            ))

    def _areas(self, tipo: str, ambientes: list[Ambiente], catalogo: dict) -> list[ItemQuantitativo]:
        grupos: dict[str, list[Ambiente]] = {}
        for a in ambientes:
            if tipo in a.codigos:
                grupos.setdefault(a.codigos[tipo], []).append(a)
        out = []
        for cod in sorted(grupos):
            amb = grupos[cod]
            medidos = [a for a in amb if a.area_contorno_m2 is not None]
            q = sum(a.area_contorno_m2 if a.area_contorno_m2 is not None else a.area_rotulo for a in amb)
            obs = f"{len(amb)} ambiente(s). "
            obs += "Área medida no contorno." if len(medidos) == len(amb) else (
                f"Área declarada nos rótulos em {len(amb) - len(medidos)} ambiente(s), não medida.")
            out.append(ItemQuantitativo(
                disciplina=DISC, codigo=f"ACB-{tipo.upper()}-{cod}",
                descricao=f"{NOME_TIPO[tipo]} {cod}: {catalogo.get(tipo, {}).get(cod, 'código fora do quadro')}",
                unidade="m²", quantidade=round(q, 4), detalhe=", ".join(sorted({a.nome for a in amb}))[:200],
                handles=[a.handle for a in amb], observacao=obs,
            ))
        return out

    def _pe_menos_laje(self) -> float | None:
        """Altura até a laje: pé-direito descontada a espessura da laje (os dois informados)."""
        pd, el = self.par.get("pe_direito"), self.par.get("espessura_laje")
        if not isinstance(pd, (int, float)) or not isinstance(el, (int, float)) or pd - el <= 0:
            return None
        return float(pd) - float(el)

    def _valor_altura(self, v) -> float | None:
        if v is None or v == "":
            return None
        if isinstance(v, str):
            if v.strip().lower() in ("teto", "laje"):
                return self._pe_menos_laje()
            try:
                return float(v.replace(",", "."))
            except ValueError:
                return None
        return float(v)

    def _altura(self, cod: str) -> float | None:
        return self._valor_altura(self.par.get(f"altura_parede_{cod}"))

    def _altura_ambiente(self, nome: str) -> float | None:
        return self._valor_altura(self.par.get(f"altura_ambiente_{_chave(nome)}"))

    def _altura_de_corte(self, nome: str) -> float | None:
        """Altura lida no corte para este ambiente.

        Primeiro pelo nome igual. Se não houver, por pedaço de nome em comum ("COZ." do corte
        para "COZ. / SERV." da planta), e só quando todos os cortes parecidos dão a mesma
        altura — o que casou por aproximação fica registrado para virar pendência."""
        exato = self.alturas_corte.get(_chave(nome))
        if exato is not None:
            return exato[0]
        meus = _partes(nome)
        # a busca por aproximação olha tudo o que foi lido, inclusive os nomes que conflitam
        # entre si: um conflito parecido tem de barrar o casamento, não desaparecer dele
        achados = [
            (h, bruto)
            for chave, vals in self.lidas_corte.items()
            if any(_mesmo_pedaco(x, y) for x in meus for y in _partes(chave))
            for h, bruto in vals
        ]
        if not achados or len({round(h, 3) for h, _ in achados}) != 1:
            return None
        self.aproximados[nome] = achados[0][1]
        return achados[0][0]

    # ------------------------------------------------------------------ vãos
    def _chave_vao(self, v: detector.Vao, f: float) -> str:
        return f"{v.tipo}_{round(v.largura * f * 100)}"

    def _desconto_vao(self, v: detector.Vao, f: float, h_parede: float) -> tuple[str, float | None, float | None]:
        """(situação, área do vão, desconto) de um vão numa parede revestida até `h_parede`.

        Regra: só vão com área ACIMA de 2 m² é descontado; até 2 m² entra cheio. A altura (e o
        peitoril, na janela) não está na planta: vem de Parâmetros. Sem ela, o vão só dispensa
        a altura quando nem com a altura máxima possível (pé-direito − laje) passa de 2 m²."""
        chave = self._chave_vao(v, f)
        w = v.largura * f
        alt = self._valor_altura(self.par.get(f"altura_vao_{chave}"))
        if alt is None:
            hmax = self._pe_menos_laje()
            if hmax is not None and w * hmax <= LIMITE_VAO_M2:
                return "cheio", None, 0.0
            return "sem_altura", None, None
        area = w * alt
        if area <= LIMITE_VAO_M2:
            return "cheio", area, 0.0
        if v.tipo == "porta":
            return "descontado", area, w * min(alt, h_parede)
        peit = self._valor_altura(self.par.get(f"peitoril_vao_{chave}"))
        if peit is None:
            return "sem_peitoril", area, None
        return "descontado", area, w * max(0.0, min(h_parede, peit + alt) - peit)

    def _resumo_vaos(self) -> list[dict]:
        """Tipos de vão (tipo + largura) que abrem para paredes revestidas, para o quadro em Parâmetros."""
        tipos: dict[str, dict] = {}
        for reg in self.alturas_parede:
            for v in reg["vaos"]:
                t = tipos.setdefault(v["chave"], {
                    "chave": v["chave"], "tipo": v["chave"].split("_")[0], "largura_m": round(v["largura_m"], 2),
                    "handles": set(), "ambientes": set(), "situacoes": set(),
                })
                t["handles"].add(v["handle"])
                t["ambientes"].add(reg["nome"])
                if v["situacao"]:
                    t["situacoes"].add(v["situacao"])
        return [
            {**{k: v for k, v in t.items() if k != "handles"}, "quantidade": len(t["handles"]),
             "ambientes": sorted(t["ambientes"]), "situacoes": sorted(t["situacoes"])}
            for _, t in sorted(tipos.items(), key=lambda kv: (kv[1]["tipo"], kv[1]["largura_m"]))
        ]

    def _paredes(self, ambientes: list[Ambiente], catalogo: dict, pend: list[Pendencia]) -> list[ItemQuantitativo]:
        f = self._f
        grupos: dict[str, list[Ambiente]] = {}
        for a in ambientes:
            if "parede" in a.codigos:
                grupos.setdefault(a.codigos["parede"], []).append(a)
        tol = 0.02 / f
        out = []
        faltam_vao: dict[str, dict] = {}  # chave -> {tipo, largura, n, ambientes, falta}
        nao_cortados: list[Ambiente] = []
        trocadas: dict[str, tuple[float | None, float]] = {}  # ambiente -> (altura digitada, altura do corte)
        for cod in sorted(grupos):
            amb = grupos[cod]
            h_cod = self._altura(cod)
            alturas: dict[str, tuple[float, str]] = {}  # handle -> (altura, origem)
            do_corte: dict[str, float] = {}  # handle -> altura lida no corte, usada ou não
            for a in amb:
                hc = self._altura_de_corte(a.nome)
                if hc is None:
                    nao_cortados.append(a)
                else:
                    do_corte[a.handle] = hc
                ha = self._altura_ambiente(a.nome)
                bruto_a = self.par.get(f"altura_ambiente_{_chave(a.nome)}")
                bruto_c = self.par.get(f"altura_parede_{cod}")
                ate_laje = lambda v: isinstance(v, str) and v.strip().lower() in ("teto", "laje")
                if hc is not None and bruto_a not in (None, ""):
                    # o que o usuário digita para o ambiente vence o corte (que pode ter casado por nome
                    # parecido); "laje" sem pé-direito fica pendente, em vez de voltar calado ao corte
                    self.aproximados.pop(a.nome, None)
                    trocadas[a.nome] = (ha, hc)
                    if ha is not None:
                        origem = "pé-direito − laje" if ate_laje(bruto_a) else "informada no ambiente"
                        alturas[a.handle] = (ha, f"{origem}, substitui {_m(hc)} do corte")
                elif hc is not None:
                    alturas[a.handle] = (hc, "corte")
                elif ha is not None:
                    alturas[a.handle] = (ha, "pé-direito − laje" if ate_laje(bruto_a) else "informada no ambiente")
                elif h_cod is not None:
                    alturas[a.handle] = (h_cod, "pé-direito − laje" if ate_laje(bruto_c) else f"informada para a parede {cod}")
            sem_altura = [a for a in amb if a.handle not in alturas]
            medidos = [a for a in amb if a.perimetro_m is not None]
            total, ok, n_desc, area_desc, n_cheios = 0.0, True, 0, 0.0, 0
            for a in amb:
                h = alturas.get(a.handle, (None, ""))[0]
                reg = {
                    "nome": a.nome, "codigo": cod, "handle": a.handle, "altura_m": h,
                    "altura_corte_m": do_corte.get(a.handle),
                    "parametro": f"altura_ambiente_{_chave(a.nome)}",
                    "origem_altura": alturas.get(a.handle, (None, None))[1], "perimetro_m": a.perimetro_m,
                    "area_bruta_m2": None, "desconto_vaos_m2": None, "area_liquida_m2": None, "vaos": [],
                }
                self.alturas_parede.append(reg)
                meus = detector.vaos_no_contorno(self.vaos, a.trechos_parede, tol) if a.perimetro_m is not None else []
                for v in meus:
                    reg["vaos"].append({"bloco": v.bloco, "handle": v.handle, "chave": self._chave_vao(v, f),
                                        "largura_m": round(v.largura * f, 3), "area_m2": None, "situacao": None,
                                        "desconto_m2": None})
                if h is None or a.perimetro_m is None:
                    ok = False
                    continue
                bruta = a.perimetro_m * h
                desc, falta = 0.0, False
                for v, rv in zip(meus, reg["vaos"]):
                    situ, area, d = self._desconto_vao(v, f, h)
                    chave = rv["chave"]
                    rv.update(area_m2=None if area is None else round(area, 4), situacao=situ,
                              desconto_m2=None if d is None else round(d, 4))
                    if d is None:
                        falta = True
                        g = faltam_vao.setdefault(chave, {"tipo": v.tipo, "largura_m": round(v.largura * f, 2), "n": set(),
                                                          "ambientes": set(), "falta": situ})
                        g["n"].add(v.handle)
                        g["ambientes"].add(a.nome)
                    elif situ == "descontado":
                        desc += d
                        n_desc += 1
                    else:
                        n_cheios += 1
                desc = min(desc, bruta)
                area_desc += desc
                reg["area_bruta_m2"] = round(bruta, 4)
                if falta:
                    ok = False
                    continue
                reg["desconto_vaos_m2"] = round(desc, 4)
                reg["area_liquida_m2"] = round(bruta - desc, 4)
                total += bruta - desc
            q = round(total, 4) if ok and not sem_altura and len(medidos) == len(amb) else None
            if sem_altura:
                nomes = ", ".join(sorted({a.nome for a in sem_altura}))[:200]
                pend.append(Pendencia(
                    DISC, Severidade.BLOQUEANTE,
                    f"Parede {cod}: altura do revestimento não informada para {len(sem_altura)} ambiente(s) ({nomes}).",
                    acao_sugerida="Informe a altura de cada ambiente em Parâmetros (ou marque 'pé-direito − laje'), "
                                  "ou envie um corte que passe por eles.",
                ))
            obs = (f"{len(amb)} ambiente(s). Perímetro do contorno × altura, menos os vãos de porta e janela acima de "
                   f"2 m² ({n_desc} descontado(s), {_m2(area_desc)}); vãos de até 2 m² entram cheios ({n_cheios}). Sem perdas.")
            if len(medidos) < len(amb):
                obs = f"{len(amb) - len(medidos)} de {len(amb)} ambiente(s) sem contorno: área não medida."
            usadas = sorted({(a.nome, alturas[a.handle][0], alturas[a.handle][1]) for a in amb if a.handle in alturas})
            if usadas:
                obs += " Altura usada: " + "; ".join(f"{n} {_m(h)} ({o})" for n, h, o in usadas)[:600] + "."
            out.append(ItemQuantitativo(
                disciplina=DISC, codigo=f"ACB-PAREDE-{cod}",
                descricao=f"Parede {cod}: {catalogo.get('parede', {}).get(cod, 'código fora do quadro')}",
                unidade="m²", quantidade=q, detalhe=", ".join(sorted({a.nome for a in amb}))[:200],
                handles=[a.handle for a in amb], observacao=obs,
            ))

        if trocadas:
            lista = "; ".join(f"{n}: {'pendente' if ha is None else _m(ha)} (corte: {_m(hc)})" for n, (ha, hc) in sorted(trocadas.items()))
            pend.append(Pendencia(
                DISC, Severidade.ALERTA,
                f"Altura informada em Parâmetros usada no lugar da altura do corte em {len(trocadas)} ambiente(s): {lista}.",
                acao_sugerida="Para voltar à altura do corte, apague o valor do ambiente em Parâmetros.",
            ))
        if self.cortes_enviados and nao_cortados:
            nomes = sorted({a.nome for a in nao_cortados})
            com = [n for n in nomes if self._altura_ambiente(n) is not None]
            msg = (f"O(s) corte(s) não representam todos os ambientes: {len(nomes)} ambiente(s) da planta sem altura "
                   f"lida no corte: {', '.join(nomes)[:400]}.")
            if com:
                msg += f" Já com altura informada à mão: {', '.join(com)[:200]}."
            pend.append(Pendencia(
                DISC, Severidade.ALERTA, msg,
                handles=[a.handle for a in nao_cortados],
                acao_sugerida="Preencha a altura desses ambientes em Parâmetros > Altura do revestimento por ambiente. "
                              "A opção 'pé-direito − laje' usa o pé-direito descontada a espessura da laje.",
            ))
        if faltam_vao:
            def desc_g(c, g):
                nome = "janela" if g["tipo"] == "janela" else "porta"
                o_que = "peitoril" if g["falta"] == "sem_peitoril" else "altura"
                return f"{nome} {_m(g['largura_m'])} × {len(g['n'])} ({o_que})"
            pend.append(Pendencia(
                DISC, Severidade.BLOQUEANTE,
                "Vãos sem altura informada (a planta não tem a altura das esquadrias, e só vãos acima de 2 m² são "
                "descontados): " + ", ".join(desc_g(c, g) for c, g in sorted(faltam_vao.items())) + ".",
                acao_sugerida="Informe altura (e peitoril, nas janelas) de cada tipo de vão em Parâmetros > Vãos, "
                              "conforme o quadro de esquadrias.",
            ))
        return out
