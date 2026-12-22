"""Quantidade só sai quando os dados existem: Excel, vãos, altura do corte, repetições e alvenaria."""

import json

import ezdxf
import pytest
from openpyxl import load_workbook

from quantum.agentes.paineis import AgentePaineis
from quantum.navegador import processar_dxf
from quantum.orquestrador import analisar
from quantum.relatorio import para_markdown, para_xlsx

from test_acabamentos import _ac, criar_corte, criar_planta_acabamentos
from test_paineis import PAR, criar_planta_falada
from test_planta_falada import criar_arquitetura, parede


def _itens(rel):
    return {i.codigo: i for i in rel.itens}


# ---------------------------------------------------------------- 1. Excel de paredes
def test_excel_nao_calcula_com_dado_faltando(tmp_path):
    arq, saida = tmp_path / "f.dxf", tmp_path / "s.xlsx"
    criar_planta_falada(arq)
    par = {k: v for k, v in PAR.items() if k != "contrapiso"}
    para_xlsx(analisar(arq, parametros=par), saida)
    ws = load_workbook(saida)["Paredes e Paineis"]
    linha = next(r for r in range(6, ws.max_row + 1) if ws.cell(r, 8).value == "PERFIL 70MM + ST + ST")
    # célula vazia vale zero numa conta do Excel: a fórmula tem de testar se os três valores existem
    assert ws[f"M{linha}"].value is None
    assert ws[f"P{linha}"].value == f'=IF(COUNT(L{linha},M{linha},O{linha})=3,L{linha}-M{linha}-O{linha},"pendente")'
    for col in ("Q", "U", "V", "W", "AB"):
        assert "ISNUMBER" in ws[f"{col}{linha}"].value and "pendente" in ws[f"{col}{linha}"].value


# ---------------------------------------------------------------- 2. vão sem medida
def test_vao_sem_medida_deixa_a_parede_sem_quantidade(tmp_path):
    arq, saida = tmp_path / "f.dxf", tmp_path / "s.xlsx"
    criar_planta_falada(arq)
    rel = analisar(arq, parametros={k: v for k, v in PAR.items() if not k.startswith("vao_P15")})
    t14 = next(l for l in rel.paineis["linhas"] if l["especificacao"] == "ALVENARIA TIJOLO DE 14CM")
    assert t14["area_total_m2"] is None and t14["vaos_sem_medida"] == ["P15"]
    it = _itens(rel)
    assert it["PAR-ALVENARIA-TIJOLO-DE-14CM"].quantidade is None
    assert it["INS-TIJOLO-CERAMICO-14CM-(M2)"].quantidade is None
    assert it["INS-MARCACAO-DE-TIJOLO-CERAMICO-(M)"].quantidade == pytest.approx(23.0)  # só depende do comprimento
    assert it["PAR-PERFIL-70MM-+-ST-+-ST"].quantidade == pytest.approx(2 * 4 * 2.63)  # as outras seguem medidas
    para_xlsx(rel, saida)
    ws = load_workbook(saida)["Paredes e Paineis"]
    linha = next(r for r in range(6, ws.max_row + 1) if ws.cell(r, 8).value == "ALVENARIA TIJOLO DE 14CM")
    assert ws[f"S{linha}"].value == "pendente"


def test_insumo_com_linha_pendente_nao_sai_pela_metade():
    base = {"rep": 1, "qtde": 1, "perimetro_m": 4.0}
    itens = AgentePaineis()._itens([
        {**base, "especificacao": "PERFIL 70MM + ST + ST", "area_total_m2": 10.0},
        {**base, "especificacao": "PERFIL 70MM + ST + RU", "area_total_m2": None},
        {**base, "especificacao": "PERFIL 70MM + ST + ST", "area_total_m2": 5.0},
    ])
    it = {i.codigo: i.quantidade for i in itens}
    assert it["PAR-PERFIL-70MM-+-ST-+-ST"] == 15.0
    assert it["INS-CHAPA-ST-(M2)"] is None  # uma parte das chapas ST está pendente


# ---------------------------------------------------------------- 3. altura digitada × corte
def test_altura_digitada_substitui_a_do_corte(tmp_path):
    arq, corte = tmp_path / "a.dxf", tmp_path / "c.dxf"
    criar_planta_acabamentos(arq)
    criar_corte(corte)
    rel = analisar(arq, cortes=[corte], parametros={"altura_ambiente_BANHO": 1.2})
    banho = next(a for a in rel.acabamentos["alturas_parede"] if a["nome"] == "BANHO")
    assert banho["altura_m"] == pytest.approx(1.2) and banho["altura_corte_m"] == pytest.approx(2.49)
    assert "substitui" in banho["origem_altura"]
    assert _ac(rel)["ACB-PAREDE-01"].quantidade == pytest.approx(7 * 1.2)
    aviso = next(p for p in rel.pendencias if "no lugar da altura do corte" in p.mensagem)
    assert "BANHO" in aviso.mensagem and "1,20 m" in aviso.mensagem and "2,49 m" in aviso.mensagem


def test_laje_marcada_sem_pe_direito_nao_cai_na_altura_do_corte(tmp_path):
    arq, corte = tmp_path / "a.dxf", tmp_path / "c.dxf"
    criar_planta_acabamentos(arq)
    criar_corte(corte)
    rel = analisar(arq, cortes=[corte], parametros={"altura_ambiente_BANHO": "laje"})
    banho = next(a for a in rel.acabamentos["alturas_parede"] if a["nome"] == "BANHO")
    assert banho["altura_m"] is None
    assert _ac(rel)["ACB-PAREDE-01"].quantidade is None


# ---------------------------------------------------------------- 4. repetições
def test_repeticoes_aparecem_em_todos_os_itens(tmp_path):
    arq, saida = tmp_path / "a.dxf", tmp_path / "s.xlsx"
    criar_planta_acabamentos(arq)
    rel = analisar(arq, parametros={"_repeticoes": 10})
    piso = _ac(rel)["ACB-PISO-01"]
    assert piso.quantidade == pytest.approx(12.0) and piso.quantidade_total == pytest.approx(120.0)
    assert _ac(rel)["ACB-PAREDE-01"].quantidade_total is None  # pendente continua pendente
    assert "| 12,00 | 120,00 | m² |" in para_markdown(rel)
    para_xlsx(rel, saida)
    ws = load_workbook(saida)["Quantitativos"]
    cab = [c.value for c in ws[1]]
    linha = next(r for r in ws.iter_rows(min_row=2, values_only=True) if r[1] == "ACB-PISO-01")
    assert linha[cab.index("Quantidade por pavimento")] == pytest.approx(12.0)
    assert linha[cab.index("Total com repetições (×10)")] == pytest.approx(120.0)


def test_repeticoes_nao_contam_duas_vezes_nas_paredes(tmp_path):
    arq = tmp_path / "f.dxf"
    criar_planta_falada(arq)
    it = _itens(analisar(arq, parametros={**PAR, "_repeticoes": 3}))["PAR-PERFIL-70MM-+-ST-+-ST"]
    assert it.quantidade == pytest.approx(2 * 4 * 2.63, abs=1e-3)
    assert it.quantidade_total == pytest.approx(3 * 2 * 4 * 2.63, abs=1e-3)


def test_orcamento_usa_o_total_com_repeticoes(tmp_path):
    arq, tab = tmp_path / "a.dxf", tmp_path / "p.csv"
    criar_planta_acabamentos(arq)
    tab.write_text("item_quantum;detalhe;codigo_ref;descricao;unidade;preco_unitario;fonte;data_base\n"
                   "ACB-PISO-01;;R;Piso;m²;10,00;Teste;12/2026\n", encoding="utf-8")
    rel = analisar(arq, parametros={"_repeticoes": 10}, tabela_precos=tab)
    assert rel.total_orcamento == pytest.approx(1200.0)


# ---------------------------------------------------------------- 5. alvenaria pelo eixo
def test_alvenaria_medida_pelo_eixo_e_nao_pela_soma_das_faces(tmp_path):
    arq = tmp_path / "arq.dxf"
    criar_arquitetura(arq)  # duas paredes de alvenaria de 4 m (16 m de faces) e uma de drywall de 4 m (16 m de linhas)
    rel = analisar(arq, parametros={"pe_direito": 2.8})
    it = _itens(rel)
    assert it["ARQ-PAREDES"].quantidade == pytest.approx(8.0, abs=0.4)
    assert it["ARQ-PAREDES-AREA"].quantidade == pytest.approx(it["ARQ-PAREDES"].quantidade * 2.8)
    assert it["ARQ-DRYWALL"].quantidade == pytest.approx(4.0, abs=0.2)
    assert "eixo" in it["ARQ-PAREDES"].descricao


def test_mureta_usa_a_altura_do_desenho_na_area_de_alvenaria(tmp_path):
    arq = tmp_path / "m.dxf"
    doc = ezdxf.new("R2018")
    doc.header["$INSUNITS"] = 6
    msp = doc.modelspace()
    parede(msp, "ALVENARIA", 0, 0, 10, 0, (-0.07, 0.07))
    msp.add_text("MURETA h=0,20m", dxfattribs={"insert": (5, 0.3), "layer": "TEXTO"})
    doc.saveas(arq)
    it = _itens(analisar(arq, parametros={"pe_direito": 2.8}))
    assert it["ARQ-PAREDES-AREA"].quantidade == pytest.approx(it["ARQ-PAREDES"].quantidade * 0.2)


def test_parede_que_nao_virou_eixo_e_avisada(tmp_path):
    arq = tmp_path / "s.dxf"
    criar_arquitetura(arq)
    assert not [p for p in analisar(arq).pendencias if "longe de qualquer eixo" in p.mensagem]
    doc = ezdxf.readfile(arq)
    doc.modelspace().add_line((20, 0), (25, 0), dxfattribs={"layer": "ALVENARIA"})  # face sem par
    doc.saveas(arq)
    aviso = next(p for p in analisar(arq).pendencias if "longe de qualquer eixo" in p.mensagem)
    assert "5,0 m de linhas de alvenaria" in aviso.mensagem


# ---------------------------------------------------------------- 14. corte sem unidade
def _corte_sem_unidade(tmp_path):
    corte = tmp_path / "c.dxf"
    criar_corte(corte)
    doc = ezdxf.readfile(corte)
    doc.header["$INSUNITS"] = 0
    doc.saveas(corte)
    return corte


def test_corte_sem_unidade_vira_pendencia_e_nao_derruba_a_analise(tmp_path):
    arq, corte = tmp_path / "a.dxf", _corte_sem_unidade(tmp_path)
    criar_planta_acabamentos(arq)
    rel = analisar(arq, cortes=[corte])
    assert _ac(rel)["ACB-PISO-01"].quantidade == pytest.approx(12.0)
    p = next(p for p in rel.pendencias if "c.dxf" in p.mensagem and "nidade" in p.mensagem)
    assert p.severidade.value == "bloqueante"


def test_unidade_do_corte_informada_no_site(tmp_path):
    arq, corte = tmp_path / "a.dxf", _corte_sem_unidade(tmp_path)
    criar_planta_acabamentos(arq)
    cortes = [{"caminho": str(corte), "nome": "Corte AA.dxf", "unidade": "m"}]
    r = json.loads(processar_dxf(str(arq), "{}", None, json.dumps(cortes)))["resultado"]
    banho = next(a for a in r["acabamentos"]["alturas_parede"] if a["nome"] == "BANHO")
    assert banho["altura_m"] == pytest.approx(2.49)
    cortes[0]["unidade"] = None
    r = json.loads(processar_dxf(str(arq), "{}", None, json.dumps(cortes)))["resultado"]
    assert any("Corte AA.dxf" in p["mensagem"] for p in r["pendencias"])
