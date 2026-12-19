"""Orçamentos: etapas, itens, BDI, curva ABC e exportação.

Os orçamentos ficam num banco próprio: PostgreSQL se houver DATABASE_URL (site publicado);
senão SQLite em ORCAMENTOS_DB (padrão app/orcamentos.sqlite).
A base de preços (ORSE/SINAPI) é só leitura.
"""
import io
import json
import os
import threading
from collections import defaultdict
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Literal, Optional

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import StreamingResponse
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from pydantic import BaseModel, Field

import banco_orc

AQUI = Path(__file__).parent
ORC_DB = os.environ.get('ORCAMENTOS_DB', str(AQUI / 'orcamentos.sqlite'))
LIMITE_A, LIMITE_B = 0.80, 0.95  # curva ABC: A até 80% acumulado, B até 95%, C o restante

router = APIRouter(prefix='/api')
_base_conn = None  # definido por server.py


_local = threading.local()


def configurar(conn_base):
    """Guarda como abrir a base de preços. Cada linha de execução reaproveita a sua conexão (só leitura): abrir uma
    nova a cada consulta custava tempo e memória em orçamentos com muitas composições próprias."""
    global _base_conn, _meses

    def reaproveitada():
        c = getattr(_local, 'c', None)
        if c is None:
            c = _local.c = conn_base()
            c.execute('PRAGMA cache_size = -2000')  # até 2 MB de páginas por conexão
        return c
    _base_conn = reaproveitada
    _meses = None
    with orc() as c:
        c.executescript(banco_orc.ESQUEMA_SQLITE)
        if not c.execute('SELECT 1 FROM base_propria LIMIT 1').fetchone():
            # a primeira base própria: herda o nome que a empresa já tinha escolhido (quando só existia uma)
            n = c.execute("SELECT valor FROM config WHERE chave = 'nome_base_propria'").fetchone()
            c.execute("INSERT INTO base_propria (id, nome, descricao, criado_em) VALUES (1, ?, '', ?)", ((n['valor'] if n and n['valor'] else 'Base própria'), agora()))
            c.ajustar_sequencia('base_propria')


def orc():
    return banco_orc.conectar(ORC_DB)


def agora():
    return datetime.now().isoformat(timespec='seconds')


def r2(v):
    """Arredonda para 2 casas (meio para cima), como nas planilhas de obra pública."""
    from decimal import ROUND_HALF_UP, Decimal
    return float(Decimal(str(v)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))


# ---------- modelos ----------
TIPOLOGIAS = ('vertical', 'loteamento', 'horizontal')


class NovoOrcamento(BaseModel):
    nome: str = Field(min_length=1, max_length=200)
    cliente: str = ''
    local: str = ''
    bdi: float = Field(25.0, ge=0, le=100)
    referencia: Optional[str] = None  # mês de referência dos preços; padrão: o mais recente
    tipologia: Literal['vertical', 'loteamento', 'horizontal', ''] = ''
    torres: Optional[int] = Field(None, ge=1, le=1000)
    pavimentos: Optional[int] = Field(None, ge=1, le=500)
    aptos_pavimento: Optional[int] = Field(None, ge=1, le=500)
    unidades: Optional[int] = Field(None, ge=1, le=100000)  # lotes (loteamento) ou casas (horizontal)


class EdicaoOrcamento(BaseModel):
    nome: Optional[str] = Field(None, min_length=1, max_length=200)
    cliente: Optional[str] = None
    local: Optional[str] = None
    bdi: Optional[float] = Field(None, ge=0, le=100)
    observacoes: Optional[str] = None
    sem_complementares: Optional[bool] = None  # tira os encargos complementares do custo das composições
    bdi_no_total: Optional[bool] = None  # BDI aplicado uma vez sobre o custo direto total, e não item a item
    bases: Optional[str] = Field(None, max_length=400)  # bases vigentes: "ORSE,SINAPI,P3"; vazio = todas
    tipologia: Optional[Literal['vertical', 'loteamento', 'horizontal']] = None
    torres: Optional[int] = Field(None, ge=0, le=1000)          # 0 = apagar
    pavimentos: Optional[int] = Field(None, ge=0, le=500)
    aptos_pavimento: Optional[int] = Field(None, ge=0, le=500)
    unidades: Optional[int] = Field(None, ge=0, le=100000)
    jornada: Optional[float] = Field(None, ge=0, le=24)          # horas por dia útil; 0 = voltar ao padrão (8 h)


class NovaEtapa(BaseModel):
    titulo: str = Field(min_length=1, max_length=200)
    pai_id: Optional[int] = None  # com pai, fica dentro dele: célula construtiva › etapa › subetapa


class NovoItem(BaseModel):
    etapa_id: Optional[int] = None
    tipo: Literal['servico', 'insumo']
    base: Literal['ORSE', 'SINAPI', 'SICRO', 'PROPRIA']
    codigo: str
    quantidade: float = Field(1.0, ge=0)


class EdicaoItem(BaseModel):
    quantidade: Optional[float] = Field(None, ge=0)
    equipe_prof: Optional[dict[str, float]] = Field(None, max_length=40)  # pessoas de cada profissional da composição; {} = apagar
    modo_equipe: Optional[Literal['prazo', 'equipe']] = None  # calcular a equipe pelo prazo ou informar a equipe
    indice_prof: Optional[dict[str, float]] = Field(None, max_length=40)  # índice h/un editado por profissional; 0 = volta ao da composição
    prazo_dias: Optional[float] = Field(None, ge=0, le=10000)  # prazo de entrega do serviço em dias úteis; 0 = apagar
    etapa_id: Optional[int] = None
    ordem: Optional[int] = None


# ---------- leitura da base de preços ----------
def ref_atual(b):
    return dict(b.execute('SELECT id, descricao FROM referencia ORDER BY id DESC LIMIT 1').fetchone())


_meses = None  # {base: [meses em ordem]}: a base de preços não muda com o servidor no ar, então lê uma vez


def meses_por_base(b):
    global _meses
    if _meses is None:
        m = defaultdict(list)
        for base, ref in b.execute('SELECT DISTINCT base, referencia FROM item_busca ORDER BY base, referencia'):
            m[base].append(ref)
        _meses = dict(m)
    return _meses


def ultimo_por_base(b):
    """Mês mais recente de cada base (cada uma tem o seu calendário)."""
    return {base: meses[-1] for base, meses in meses_por_base(b).items()}


def ref_principal(b):
    """Data-base padrão de um orçamento: o mês mais recente da ORSE (a base principal); sem ORSE, o mais recente de todos."""
    return ultimo_por_base(b).get('ORSE') or ref_atual(b)['id']


def mes_para_base(b, base, ref):
    """Cada base tem o seu calendário. Se a base não tem o mês pedido, usa o mês dela mais próximo antes dele
    (ou o primeiro que ela tiver): um orçamento de agosto com itens do SICRO usa o SICRO de julho."""
    meses = meses_por_base(b).get(base, [])
    if not meses or ref in meses:
        return ref
    antes = [m for m in meses if m <= ref]
    return antes[-1] if antes else meses[0]


def preco_na_base(tipo, base, codigo, ref=None):
    if base == 'PROPRIA':
        import proprias  # composição/insumo próprio: preço calculado com o mês de cada base
        with _base_conn() as b:
            return proprias.preco(tipo, codigo, ref or ref_principal(b))
    with _base_conn() as b:
        ref = mes_para_base(b, base, ref or ref_atual(b)['id'])
        if tipo == 'servico':
            r = b.execute('''SELECT s.codigo, s.descricao, s.unidade, COALESCE(c.custo_total, s.preco) AS preco
                FROM servico s LEFT JOIN composicao c ON c.base = s.base AND c.codigo = s.codigo AND c.referencia = s.referencia
                WHERE s.base = ? AND (s.codigo = ? OR ltrim(s.codigo,'0') = ltrim(?,'0')) AND s.referencia = ?''',
                          (base, codigo, codigo, ref)).fetchone()
        else:
            r = b.execute('SELECT codigo, descricao, unidade, preco FROM insumo WHERE base = ? AND codigo = ? AND referencia = ?',
                          (base, codigo, ref)).fetchone()
        return (dict(r) | {'referencia': ref}) if r else None


# ---------- encargos complementares ----------
# Alimentação, transporte, EPI, ferramentas, exames, seguro e curso de capacitação que as bases embutem no custo da mão
# de obra. Na SINAPI vêm como itens "(... encargos complementares)" dentro de "Pedreiro com encargos complementares";
# na ORSE, como o serviço auxiliar "Encargos Complementares - Pedreiro". O SICRO não usa esse formato.
def eh_complementar(descricao):
    d = (descricao or '').lower()
    return 'encargos complementares' in d and 'com encargos complementares' not in d


@lru_cache(maxsize=60000)
def _compl_composicao(base, codigo, ref, profundidade=0):
    """Quanto do custo unitário de uma composição oficial é encargo complementar (soma pelos serviços auxiliares)."""
    if profundidade > 6:
        return 0.0
    with _base_conn() as b:
        comp = b.execute('SELECT modelo, prod_equipe FROM composicao WHERE base = ? AND codigo = ? AND referencia = ?', (base, codigo, ref)).fetchone()
        if not comp:
            return 0.0
        itens = b.execute('''SELECT secao, base, codigo, eh_servico, descricao, qtd, custo_unit, custo_total FROM composicao_item
            WHERE composicao_base = ? AND composicao = ? AND referencia = ?''', (base, codigo, ref)).fetchall()
    total = 0.0
    for i in itens:
        q = i['qtd'] or 0
        if eh_complementar(i['descricao']):
            total += i['custo_total'] if i['custo_total'] is not None else q * (i['custo_unit'] or 0)
        elif i['eh_servico']:
            if comp['modelo'] == 'DNIT' and i['secao'] in ('EQUIPAMENTO', 'MAO_DE_OBRA') and comp['prod_equipe']:
                q = q / comp['prod_equipe']
            total += q * _compl_composicao(i['base'], i['codigo'], ref, profundidade + 1)
    return total


def complementares(tipo, base, codigo, ref, descricao='', preco=None):
    """Encargos complementares embutidos no custo unitário de um item (0 se não houver)."""
    if base == 'PROPRIA':
        import proprias
        return proprias.complementares(tipo, codigo, ref)
    if eh_complementar(descricao):  # o próprio item é um encargo complementar
        return preco or 0.0
    if tipo != 'servico':
        return 0.0
    with _base_conn() as b:
        ref = mes_para_base(b, base, ref)
    return _compl_composicao(base, codigo, ref)


def explodir(b, base, codigo, fator, acc, profundidade=0, ref=None, sem_compl=False):
    """Soma em `acc` os insumos de uma composição multiplicados por `fator` (quantidade do serviço).
    Usa a composição da referência `ref` (a do item no orçamento); sem ela, a mais recente.
    Com `sem_compl`, os encargos complementares ficam de fora."""
    comp = b.execute('''SELECT modelo, prod_equipe, referencia FROM composicao WHERE base = ? AND codigo = ?
        AND (? IS NULL OR referencia = ?) ORDER BY referencia DESC LIMIT 1''', (base, codigo, ref, ref)).fetchone()
    if not comp or profundidade > 6:
        return False
    itens = b.execute('''SELECT secao, base, codigo, eh_servico, descricao, unidade, qtd, custo_unit, custo_prod, custo_total
        FROM composicao_item WHERE composicao_base = ? AND composicao = ? AND referencia = ?''',
                      (base, codigo, comp['referencia'])).fetchall()
    for i in itens:
        if sem_compl and eh_complementar(i['descricao']):
            continue
        q = i['qtd'] or 0
        if comp['modelo'] == 'DNIT' and i['secao'] in ('EQUIPAMENTO', 'MAO_DE_OBRA') and comp['prod_equipe']:
            q = q / comp['prod_equipe']
            cu = ((i['custo_total'] or 0) / i['qtd']) if i['qtd'] else (i['custo_prod'] or 0)
        else:
            cu = i['custo_unit'] if i['custo_unit'] is not None else (((i['custo_total'] or 0) / i['qtd']) if i['qtd'] else 0)
        if i['eh_servico'] and explodir(b, i['base'], i['codigo'], fator * q, acc, profundidade + 1, comp['referencia'], sem_compl):
            continue
        k = (i['base'], i['codigo'], i['secao'])
        a = acc[k]
        a['descricao'], a['unidade'], a['secao'] = i['descricao'], i['unidade'], i['secao']
        a['qtd'] += fator * q
        a['custo'] += fator * q * (cu or 0)
    return True


# ---------- cálculo ----------
CATEGORIA_PARTE = {'PESSOAL': 'mo', 'EQUIPAMENTOS': 'equip', 'SERVIÇOS DE TERCEIROS': 'terc',
                   'MÃO DE OBRA': 'mo', 'EQUIPAMENTO': 'equip',  # nomes do SICRO
                   'MAO_DE_OBRA': 'mo', 'SERVICO_TERCEIRO': 'terc'}  # insumos próprios


def dividir_custo(b, itens, ref_orc):
    """Divisão do custo direto do orçamento em mão de obra, material, equipamento e terceiros (frações de 0 a 1).
    Serviço: usa a divisão da própria composição. Insumo: entra inteiro na parte da sua categoria.
    Cada item recebe a sua divisão em `i['div']` (a planilha soma por etapa)."""
    partes = {'mo': 0.0, 'mat': 0.0, 'equip': 0.0, 'terc': 0.0}
    for i in itens:
        custo = i['quantidade'] * i.get('custo_cheio', i['custo_unit'])
        fora = custo - i['quantidade'] * i['custo_unit'] if i.get('custo_cheio') is not None else 0.0  # encargos complementares tirados
        i['div'] = None
        if not custo:
            continue
        if i['base'] == 'PROPRIA':
            import proprias  # divisão calculada pelos itens da composição própria (ou o tipo do insumo próprio)
            f = dict(proprias.divisao(i['tipo'], i['codigo'], i['referencia'] or ref_orc))
        else:
            r = b.execute('''SELECT categoria, pct_mo, pct_mat, pct_equip, pct_terc FROM item_busca
                WHERE tipo = ? AND base = ? AND codigo = ? AND referencia = ?''',
                          (i['tipo'], i['base'], i['codigo'], i['referencia'] or ref_orc)).fetchone()
            if i['tipo'] == 'servico' and r and r['pct_mo'] is not None:
                f = {k: (r['pct_' + k] or 0) for k in partes}
            elif i['tipo'] == 'insumo':
                f = {CATEGORIA_PARTE.get(r['categoria'] if r else '', 'mat'): 1.0}
            else:
                f = {'mat': 1.0}  # serviço sem composição detalhada
        v = {k: custo * f.get(k, 0) for k in partes}
        v['mat'] = max(v['mat'] - fora, 0.0)  # as bases lançam os encargos complementares como material
        soma_i = sum(v.values())
        i['div'] = {k: round(x / soma_i, 4) for k, x in v.items()} if soma_i > 0 else None
        for k in partes:
            partes[k] += v[k]
    soma = sum(partes.values())
    return {k: round(v / soma, 4) for k, v in partes.items()} if soma > 0 else None


def calcular(c, oid):
    import proprias
    with proprias.sessao(c):  # as composições próprias do orçamento são calculadas uma vez só, na mesma conexão
        return _calcular(c, oid)


def _calcular(c, oid):
    o = c.execute('SELECT * FROM orcamento WHERE id = ?', (oid,)).fetchone()
    if not o:
        raise HTTPException(404, 'Orçamento não encontrado.')
    o = dict(o)
    o['bdi_no_total'] = bool(o.get('bdi_no_total'))
    # BDI só no total: os itens e as etapas ficam a custo, e o BDI entra uma vez sobre o custo direto do orçamento
    fator_bdi = 1.0 if o['bdi_no_total'] else 1 + o['bdi'] / 100
    o['sem_complementares'] = bool(o.get('sem_complementares'))
    todas = [dict(e) for e in c.execute('SELECT * FROM etapa WHERE orcamento_id = ? ORDER BY ordem, id', (oid,))]
    itens = [dict(i) for i in c.execute('SELECT * FROM item WHERE orcamento_id = ? ORDER BY ordem, id', (oid,))]
    por_etapa = defaultdict(list)
    compl_total = 0.0
    for i in itens:
        # custo_cheio é o da base; com os encargos complementares desconsiderados, custo_unit já vem sem eles
        i['custo_cheio'] = i['custo_unit']
        try:
            i['custo_compl'] = min(max(complementares(i['tipo'], i['base'], i['codigo'], i['referencia'] or o['referencia'],
                                                      i['descricao'], i['custo_unit']), 0.0), i['custo_unit'])
        except HTTPException:
            i['custo_compl'] = 0.0  # composição própria que não existe mais
        compl_total += i['quantidade'] * i['custo_compl']
        if i['base'] == 'PROPRIA':
            import proprias
            i['base_nome'] = proprias.base_do_codigo(i['codigo'])
            i['codigo_exib'] = proprias.exibir(i['codigo'])
        if o['sem_complementares'] and i['custo_compl'] > 0:  # item sem encargo complementar fica com o custo que tem (sem arredondar de novo)
            i['custo_unit'] = r2(i['custo_cheio'] - i['custo_compl'])
        # sem BDI no item (BDI zero ou só no total), o preço é o próprio custo, com as casas que ele tiver
        i['preco_unit'] = i['custo_unit'] if fator_bdi == 1 else r2(i['custo_unit'] * fator_bdi)
        i['custo_total'] = r2(i['quantidade'] * i['custo_unit'])
        i['total'] = r2(i['quantidade'] * i['preco_unit'])
        por_etapa[i['etapa_id']].append(i)
    o['complementares'] = r2(compl_total)
    # lista plana, na ordem da planilha: cada nível seguido do que está dentro dele (célula construtiva = nivel 1,
    # etapa = 2, subetapa = 3). Cada um traz só os itens lançados direto nele; o total inclui o que está dentro.
    filhas = defaultdict(list)
    for e in todas:
        filhas[e.get('pai_id')].append(e)
    etapas = []
    total_custo = total = 0.0

    def montar(e, numero, nivel):
        e['numero'], e['nivel'] = numero, nivel
        e['itens'] = por_etapa.get(e['id'], [])
        for m, i in enumerate(e['itens'], 1):
            i['numero'] = f'{numero}.{m}'
        etapas.append(e)
        custo, tot = sum(i['custo_total'] for i in e['itens']), sum(i['total'] for i in e['itens'])
        for k, f in enumerate(filhas[e['id']], len(e['itens']) + 1):  # as de dentro numeram depois dos itens diretos
            c2, t2 = montar(f, f'{numero}.{k}', nivel + 1)
            custo += c2; tot += t2
        e['custo_total'], e['total'] = r2(custo), r2(tot)
        e['subetapas'] = len(filhas[e['id']])  # quantas há logo abaixo
        return e['custo_total'], e['total']

    for n, e in enumerate(filhas[None], 1):
        c1, t1 = montar(e, str(n), 1)
        total_custo += c1; total += t1
    o['etapas'] = etapas
    o['custo_total'] = r2(total_custo)
    soma_etapas = total
    if o['bdi_no_total']:
        o['valor_bdi'] = r2(o['custo_total'] * o['bdi'] / 100)
        total = o['custo_total'] + o['valor_bdi']
    else:
        o['valor_bdi'] = r2(total - total_custo)
    o['total'] = r2(total)
    o['qtd_itens'] = len(itens)
    refs_itens = sorted({i['referencia'] for i in itens if i['referencia']})
    o['referencias_itens'] = refs_itens
    with _base_conn() as b:
        atual = ref_atual(b)
        ultimos = ultimo_por_base(b)
        principal = ref_principal(b)
        nomes = {r['id']: r['descricao'] for r in b.execute('SELECT id, descricao FROM referencia')}
        o['divisao'] = dividir_custo(b, itens, o['referencia'])
    o['referencia_atual'] = atual
    o['referencia_descricao'] = nomes.get(o['referencia'], o['referencia'])
    # desatualizado: algum item tem mês mais antigo que o mais recente da base dele (a SINAPI chegar a setembro não
    # torna velho um item da ORSE de agosto, se a ORSE ainda não tem setembro)
    o['desatualizado'] = (any(i['referencia'] and i['referencia'] < ultimos.get(i['base'], i['referencia']) for i in itens)
                          or (not itens and o['referencia'] < principal))
    for e in etapas:
        e['peso'] = (e['total'] / soma_etapas) if soma_etapas else 0
    return o


def classificar(linhas, chave):
    total = sum(l[chave] for l in linhas) or 1
    linhas.sort(key=lambda l: -l[chave])
    acum = 0.0
    for n, l in enumerate(linhas, 1):
        anterior = acum
        acum += l[chave]
        l['posicao'] = n
        l['percentual'] = l[chave] / total
        l['acumulado'] = acum / total
        l['classe'] = 'A' if anterior / total < LIMITE_A else ('B' if anterior / total < LIMITE_B else 'C')
    return linhas


def abc_servicos(o):
    agg = {}
    for e in o['etapas']:
        for i in e['itens']:
            k = (i['tipo'], i['base'], i['codigo'])
            a = agg.setdefault(k, {'tipo': i['tipo'], 'base': i['base'], 'codigo': i['codigo'], 'descricao': i['descricao'],
                                   'unidade': i['unidade'], 'quantidade': 0.0, 'preco_unit': i['preco_unit'], 'total': 0.0, 'itens': []})
            a['quantidade'] += i['quantidade']; a['total'] += i['total']; a['itens'].append(i['numero'])
    return classificar(list(agg.values()), 'total')


def abc_insumos(o):
    acc = defaultdict(lambda: {'qtd': 0.0, 'custo': 0.0})
    with _base_conn() as b:
        for e in o['etapas']:
            for i in e['itens']:
                if i['tipo'] == 'servico' and explodir(b, i['base'], i['codigo'], i['quantidade'], acc, ref=i['referencia'], sem_compl=o['sem_complementares']):
                    continue
                if i['tipo'] == 'servico':  # serviço sem composição: entra como ele mesmo
                    k = (i['base'], i['codigo'], 'SERVICO_SEM_COMPOSICAO')
                else:  # insumo lançado direto: a seção vem da categoria dele (material, mão de obra...)
                    k = (i['base'], i['codigo'], _secao_insumo(b, i, o['referencia']))
                a = acc[k]
                a['descricao'], a['unidade'], a['secao'] = i['descricao'], i['unidade'], k[2]
                a['qtd'] += i['quantidade']; a['custo'] += i['quantidade'] * i['custo_unit']
    # junta o mesmo insumo vindo de seções diferentes
    junto = {}
    for (base, cod, secao), a in acc.items():
        j = junto.setdefault((base, cod), {'base': base, 'codigo': cod, 'descricao': a['descricao'], 'unidade': a['unidade'],
                                           'secao': secao, 'quantidade': 0.0, 'custo_total': 0.0})
        j['quantidade'] += a['qtd']; j['custo_total'] += a['custo']
    linhas = [j | {'custo_unit': (j['custo_total'] / j['quantidade']) if j['quantidade'] else 0} for j in junto.values() if j['custo_total'] > 0]
    return classificar(linhas, 'custo_total')


SECAO_PARTE = {'mo': 'MAO_DE_OBRA', 'mat': 'MATERIAL', 'equip': 'EQUIPAMENTO', 'terc': 'SERVICO_TERCEIRO'}


def _secao_insumo(b, i, ref_orc):
    if i['base'] == 'PROPRIA':
        import proprias
        with proprias._calculo(i['referencia'] or ref_orc) as calc:
            ins = calc.insumo_proprio(i['codigo'])
        return ins['secao'] if ins else 'MATERIAL'
    r = b.execute('SELECT categoria FROM item_busca WHERE tipo = ? AND base = ? AND codigo = ? AND referencia = ?',
                  ('insumo', i['base'], i['codigo'], i['referencia'] or ref_orc)).fetchone()
    return SECAO_PARTE[CATEGORIA_PARTE.get(r['categoria'] if r else '', 'mat')]


def resumo_abc(linhas, chave):
    out = {}
    for cl in 'ABC':
        g = [l for l in linhas if l['classe'] == cl]
        out[cl] = {'itens': len(g), 'valor': r2(sum(l[chave] for l in g))}
    return out


# ---------- rotas ----------
@router.get('/orcamentos')
def listar():
    with orc() as c:
        rows = c.execute('''SELECT o.*, (SELECT COUNT(*) FROM item i WHERE i.orcamento_id = o.id) AS qtd_itens
            FROM orcamento o ORDER BY atualizado_em DESC''').fetchall()
        out = []
        for r in rows:
            o = calcular(c, r['id'])
            out.append({k: o[k] for k in ('id', 'nome', 'cliente', 'local', 'referencia', 'bdi', 'total', 'qtd_itens', 'atualizado_em', 'desatualizado', 'custo_total', 'divisao', 'sem_complementares', 'bdi_no_total')})
        return out


@router.post('/orcamentos', status_code=201)
def criar(d: NovoOrcamento):
    with _base_conn() as b:
        ref = d.referencia or ref_principal(b)
        if not b.execute('SELECT 1 FROM referencia WHERE id = ?', (ref,)).fetchone():
            raise HTTPException(404, f'O mês {ref} não está carregado.')
    with orc() as c:
        rep = _repeticao(d.tipologia, d.torres, d.pavimentos, d.aptos_pavimento, d.unidades)
        cur = c.execute('''INSERT INTO orcamento (nome, cliente, local, referencia, bdi, criado_em, atualizado_em,
                             tipologia, torres, pavimentos, aptos_pavimento, unidades) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)''',
                        (d.nome.strip(), d.cliente.strip(), d.local.strip(), ref, d.bdi, agora(), agora(), d.tipologia,
                         rep['torres'], rep['pavimentos'], rep['aptos_pavimento'], rep['unidades']))
        # começa com uma célula construtiva; as etapas entram nela pelo botão "+ Etapa"
        c.execute('INSERT INTO etapa (orcamento_id, ordem, titulo) VALUES (?, 1, ?)', (cur.lastrowid, 'Obra'))
        return calcular(c, cur.lastrowid)


@router.get('/orcamentos/{oid}')
def obter(oid: int):
    with orc() as c:
        return calcular(c, oid)


@router.patch('/orcamentos/{oid}')
def editar(oid: int, d: EdicaoOrcamento):
    campos = {k: v for k, v in d.model_dump().items() if v is not None}
    for k in ('sem_complementares', 'bdi_no_total'):
        if k in campos:
            campos[k] = int(campos[k])
    for k in ('torres', 'pavimentos', 'aptos_pavimento', 'unidades', 'jornada'):
        if campos.get(k) == 0:
            campos[k] = None  # zero apaga o dado
    if 'tipologia' in campos:  # ao trocar de tipologia, os dados de repetição que não valem para ela saem
        campos.update({k: v for k, v in _repeticao(campos['tipologia'], 1, 1, 1, 1).items() if v is None})
    with orc() as c:
        calcular(c, oid)
        if campos:
            sets = ', '.join(f'{k} = ?' for k in campos)
            c.execute(f'UPDATE orcamento SET {sets}, atualizado_em = ? WHERE id = ?', list(campos.values()) + [agora(), oid])
        return calcular(c, oid)


def _repeticao(tipologia, torres, pavimentos, aptos, unidades):
    """Só os dados de repetição que valem para a tipologia: vertical usa torres, pavimentos e apartamentos por pavimento;
    loteamento e horizontal usam o número de lotes ou de casas."""
    if tipologia == 'vertical':
        return {'torres': torres, 'pavimentos': pavimentos, 'aptos_pavimento': aptos, 'unidades': None}
    if tipologia in ('loteamento', 'horizontal'):
        return {'torres': None, 'pavimentos': None, 'aptos_pavimento': None, 'unidades': unidades}
    return {'torres': None, 'pavimentos': None, 'aptos_pavimento': None, 'unidades': None}


@router.delete('/orcamentos/{oid}')
def excluir(oid: int):
    with orc() as c:
        o = c.execute('SELECT * FROM orcamento WHERE id = ?', (oid,)).fetchone()
        if not o:
            raise HTTPException(404, 'Orçamento não encontrado.')
        desfazer = {'tipo': 'orcamento', 'orcamento': dict(o),
                    'etapas': _maes_primeiro([dict(r) for r in c.execute('SELECT * FROM etapa WHERE orcamento_id = ?', (oid,))]),
                    'itens': [dict(r) for r in c.execute('SELECT * FROM item WHERE orcamento_id = ?', (oid,))]}
        c.execute('DELETE FROM orcamento WHERE id = ?', (oid,))
        return {'desfazer': desfazer}


def _maes_primeiro(etapas):
    """Ordena para que cada etapa venha depois da sua mãe (a mãe precisa existir antes, ao recriar)."""
    ids = {e.get('id') for e in etapas}
    pai = {e.get('id'): e.get('pai_id') for e in etapas}
    def prof(e):
        n, p = 0, e.get('pai_id')
        while p in ids and n < 10:
            n += 1; p = pai.get(p)
        return n
    return sorted(etapas, key=prof)


@router.post('/orcamentos/{oid}/duplicar', status_code=201)
def duplicar(oid: int):
    with orc() as c:
        o = calcular(c, oid)
        cur = c.execute('''INSERT INTO orcamento (nome, cliente, local, referencia, bdi, observacoes, criado_em, atualizado_em, sem_complementares, bdi_no_total, bases,
                             tipologia, torres, pavimentos, aptos_pavimento, unidades, jornada)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''', (o['nome'] + ' (cópia)', o['cliente'], o['local'], o['referencia'], o['bdi'], o['observacoes'],
                                                agora(), agora(), int(o['sem_complementares']), int(o['bdi_no_total']), o.get('bases') or '',
                                                o.get('tipologia') or '', o.get('torres'), o.get('pavimentos'), o.get('aptos_pavimento'),
                                                o.get('unidades'), o.get('jornada')))
        novo = cur.lastrowid
        mapa = {}
        for e in o['etapas']:  # a etapa vem sempre antes das suas subetapas
            eid = c.execute('INSERT INTO etapa (orcamento_id, ordem, titulo, pai_id) VALUES (?,?,?,?)',
                            (novo, e['ordem'], e['titulo'], mapa.get(e.get('pai_id')))).lastrowid
            mapa[e['id']] = eid
            for i in e['itens']:
                c.execute('''INSERT INTO item (orcamento_id, etapa_id, ordem, tipo, base, codigo, descricao, unidade, quantidade, custo_unit, referencia,
                                               equipe_prof, prazo_dias, indice_prof, modo_equipe)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''', (novo, eid, i['ordem'], i['tipo'], i['base'], i['codigo'], i['descricao'],
                                                     i['unidade'], i['quantidade'], i['custo_cheio'], i['referencia'], i.get('equipe_prof') or '', i.get('prazo_dias'),
                                                     i.get('indice_prof') or '', i.get('modo_equipe') or ''))
        return calcular(c, novo)


@router.post('/orcamentos/{oid}/etapas', status_code=201)
def nova_etapa(oid: int, d: NovaEtapa):
    with orc() as c:
        calcular(c, oid)
        if d.pai_id is not None:
            if not c.execute('SELECT 1 FROM etapa WHERE id = ? AND orcamento_id = ?', (d.pai_id, oid)).fetchone():
                raise HTTPException(404, 'Etapa não encontrada neste orçamento.')
            if _nivel(c, d.pai_id) >= NIVEIS:
                raise HTTPException(422, 'Uma subetapa não pode ter outra subetapa dentro dela.')
        ordem = c.execute('SELECT COALESCE(MAX(ordem), 0) + 1 FROM etapa WHERE orcamento_id = ?', (oid,)).fetchone()[0]
        cur = c.execute('INSERT INTO etapa (orcamento_id, ordem, titulo, pai_id) VALUES (?,?,?,?)', (oid, ordem, d.titulo.strip(), d.pai_id))
        c.execute('UPDATE orcamento SET atualizado_em = ? WHERE id = ?', (agora(), oid))
        return calcular(c, oid) | {'etapa_criada': cur.lastrowid}


@router.patch('/etapas/{eid}')
def editar_etapa(eid: int, d: NovaEtapa):
    with orc() as c:
        e = c.execute('SELECT orcamento_id FROM etapa WHERE id = ?', (eid,)).fetchone()
        if not e:
            raise HTTPException(404, 'Etapa não encontrada.')
        c.execute('UPDATE etapa SET titulo = ? WHERE id = ?', (d.titulo.strip(), eid))
        return calcular(c, e['orcamento_id'])


NIVEIS = 3  # célula construtiva › etapa › subetapa
NOME_NIVEL = {1: 'célula construtiva', 2: 'etapa', 3: 'subetapa'}


def _nivel(c, eid):
    """1 para a célula construtiva, 2 para a etapa, 3 para a subetapa."""
    n = 0
    while eid is not None and n < 10:
        r = c.execute('SELECT pai_id FROM etapa WHERE id = ?', (eid,)).fetchone()
        if not r:
            break
        n += 1; eid = r['pai_id']
    return n


def _descendentes(c, eid):
    """As etapas dentro desta, em qualquer profundidade, mães antes das filhas."""
    out, fila = [], [eid]
    while fila:
        filhos = [dict(r) for r in c.execute('SELECT * FROM etapa WHERE pai_id = ? ORDER BY ordem, id', (fila.pop(0),))]
        out += filhos; fila += [f['id'] for f in filhos]
    return out


def _altura(c, eid):
    """Quantos níveis há dentro desta etapa (0: nenhum)."""
    filhos = [r['id'] for r in c.execute('SELECT id FROM etapa WHERE pai_id = ?', (eid,))]
    return 1 + max(_altura(c, f) for f in filhos) if filhos else 0


def _irmas(c, e):
    """Etapas do mesmo nível, na ordem: as etapas do orçamento ou as subetapas da mesma etapa."""
    return [r['id'] for r in c.execute('SELECT id, pai_id FROM etapa WHERE orcamento_id = ? ORDER BY ordem, id', (e['orcamento_id'],))
            if r['pai_id'] == e['pai_id']]


def _reordenar_irmas(c, e, ids):
    """Grava a nova ordem das irmãs reaproveitando os números de ordem que elas já ocupavam."""
    ordens = sorted(r['ordem'] for r in c.execute('SELECT id, ordem, pai_id FROM etapa WHERE orcamento_id = ?', (e['orcamento_id'],))
                    if r['pai_id'] == e['pai_id'])
    if len(set(ordens)) < len(ordens):  # ordens repetidas (bancos antigos): numera de novo
        ordens = list(range(1, len(ids) + 1))
    for n, x in zip(ordens, ids):
        c.execute('UPDATE etapa SET ordem = ? WHERE id = ?', (n, x))


@router.post('/etapas/{eid}/mover')
def mover_etapa(eid: int, direcao: Literal['cima', 'baixo']):
    with orc() as c:
        e = c.execute('SELECT * FROM etapa WHERE id = ?', (eid,)).fetchone()
        if not e:
            raise HTTPException(404, 'Etapa não encontrada.')
        lista = _irmas(c, e)
        k = lista.index(eid); j = k - 1 if direcao == 'cima' else k + 1
        if 0 <= j < len(lista):
            lista[k], lista[j] = lista[j], lista[k]
            _reordenar_irmas(c, e, lista)
        return calcular(c, e['orcamento_id'])


@router.post('/etapas/{eid}/nivel')
def mudar_nivel(eid: int, sentido: Literal['subir', 'descer']):
    """Subir: a subetapa vira etapa e a etapa vira célula construtiva (fica logo depois da antiga mãe, levando o que tem
    dentro). Descer: entra na irmã de cima, no fim dela."""
    with orc() as c:
        e = c.execute('SELECT * FROM etapa WHERE id = ?', (eid,)).fetchone()
        if not e:
            raise HTTPException(404, 'Etapa não encontrada.')
        e = dict(e)
        if sentido == 'subir':
            if e['pai_id'] is None:
                raise HTTPException(422, 'A célula construtiva já está no nível mais alto.')
            mae = dict(c.execute('SELECT * FROM etapa WHERE id = ?', (e['pai_id'],)).fetchone())
            c.execute('UPDATE etapa SET pai_id = ? WHERE id = ?', (mae['pai_id'], eid))
            e['pai_id'] = mae['pai_id']
            lista = [x for x in _irmas(c, e) if x != eid]
            lista.insert(lista.index(mae['id']) + 1, eid)
        else:
            lista = _irmas(c, e); k = lista.index(eid)
            if k == 0:
                raise HTTPException(422, 'Não há nada acima no mesmo nível para ela entrar.')
            nova_mae = lista[k - 1]
            if _nivel(c, nova_mae) + 1 + _altura(c, eid) > NIVEIS:
                raise HTTPException(422, 'Não cabe: o orçamento vai até três níveis (célula construtiva, etapa e subetapa).')
            c.execute('UPDATE etapa SET pai_id = ? WHERE id = ?', (nova_mae, eid))
            e['pai_id'] = nova_mae
            lista = [x for x in _irmas(c, e) if x != eid] + [eid]
        # as ordens das irmãs novas são refeitas do zero (as da antiga mãe não se misturam)
        for n, x in enumerate(lista, 1):
            c.execute('UPDATE etapa SET ordem = ? WHERE id = ?', (n, x))
        c.execute('UPDATE orcamento SET atualizado_em = ? WHERE id = ?', (agora(), e['orcamento_id']))
        return calcular(c, e['orcamento_id'])


@router.delete('/etapas/{eid}')
def excluir_etapa(eid: int):
    with orc() as c:
        e = c.execute('SELECT * FROM etapa WHERE id = ?', (eid,)).fetchone()
        if not e:
            raise HTTPException(404, 'Etapa não encontrada.')
        subs = _descendentes(c, eid)
        ids = [eid] + [x['id'] for x in subs]
        itens = [dict(r) for r in c.execute('SELECT * FROM item WHERE orcamento_id = ? ORDER BY ordem, id', (e['orcamento_id'],)) if r['etapa_id'] in ids]
        desfazer = {'tipo': 'etapa', 'etapas': [dict(e)] + subs, 'itens': itens}
        c.execute('DELETE FROM etapa WHERE id = ?', (eid,))
        c.execute('UPDATE orcamento SET atualizado_em = ? WHERE id = ?', (agora(), e['orcamento_id']))
        return calcular(c, e['orcamento_id']) | {'desfazer': desfazer}


@router.post('/orcamentos/{oid}/itens', status_code=201)
def novo_item(oid: int, d: NovoItem):
    with orc() as c:
        o = c.execute('SELECT referencia FROM orcamento WHERE id = ?', (oid,)).fetchone()
        if not o:
            raise HTTPException(404, 'Orçamento não encontrado.')
    # o item entra sempre com o preço do mês de referência do orçamento
    with _base_conn() as b:
        nome = b.execute('SELECT descricao FROM referencia WHERE id = ?', (o['referencia'],)).fetchone()
        nome = nome['descricao'].removesuffix('-1') if nome else o['referencia']
    p = preco_na_base(d.tipo, d.base, d.codigo, o['referencia'])
    if not p:
        raise HTTPException(404, f'{d.codigo}/{d.base} não existe em {nome}, a data-base deste orçamento.')
    if p['preco'] is None:
        raise HTTPException(422, f'{d.codigo}/{d.base} não tem preço em {nome} e não pode entrar no orçamento.')
    with orc() as c:
        calcular(c, oid)
        etapa = d.etapa_id
        if etapa is None:
            # sem etapa indicada: os serviços ficam numa etapa (ou subetapa), nunca soltos na célula construtiva
            o_atual = calcular(c, oid)
            dentro = [e for e in o_atual['etapas'] if e['nivel'] >= 2]
            if dentro:
                etapa = dentro[-1]['id']
            else:
                celulas = [e for e in o_atual['etapas'] if e['nivel'] == 1]
                cel = celulas[-1]['id'] if celulas else c.execute('INSERT INTO etapa (orcamento_id, ordem, titulo) VALUES (?, 1, ?)', (oid, 'Obra')).lastrowid
                ordem = c.execute('SELECT COALESCE(MAX(ordem), 0) + 1 FROM etapa WHERE orcamento_id = ?', (oid,)).fetchone()[0]
                etapa = c.execute('INSERT INTO etapa (orcamento_id, ordem, titulo, pai_id) VALUES (?,?,?,?)', (oid, ordem, 'Serviços preliminares', cel)).lastrowid
        elif not c.execute('SELECT 1 FROM etapa WHERE id = ? AND orcamento_id = ?', (etapa, oid)).fetchone():
            raise HTTPException(404, 'Etapa não encontrada neste orçamento.')
        ordem = c.execute('SELECT COALESCE(MAX(ordem), 0) + 1 FROM item WHERE etapa_id = ?', (etapa,)).fetchone()[0]
        cur = c.execute('''INSERT INTO item (orcamento_id, etapa_id, ordem, tipo, base, codigo, descricao, unidade, quantidade, custo_unit, referencia)
            VALUES (?,?,?,?,?,?,?,?,?,?,?)''', (oid, etapa, ordem, d.tipo, d.base, p['codigo'], p['descricao'], p['unidade'],
                                             d.quantidade, p['preco'], p['referencia']))
        c.execute('UPDATE orcamento SET atualizado_em = ? WHERE id = ?', (agora(), oid))
        o = calcular(c, oid)
        o['item_criado'] = cur.lastrowid
        return o


class TrocaBases(BaseModel):
    bases: str = Field('', max_length=400)  # "ORSE,SINAPI,P3"; vazio = todas
    simular: bool = False


OFICIAIS = ('ORSE', 'SINAPI', 'SICRO')


def _chave_desc(descricao, unidade):
    import proprias
    return (' '.join(proprias.sem_acento(descricao or '').split()), proprias.sem_acento(unidade or '').strip())


def _substituto(b, i, ofi, pro, ref):
    """Onde o item passa a ser buscado, entre as bases marcadas: (base, código) ou None.
    Próprias: o mesmo código do SIENGE, ou a composição feita a partir do item oficial; depois a mesma descrição e unidade.
    Oficiais: a composição oficial de onde a própria saiu; depois a mesma descrição e unidade no mês do orçamento."""
    import proprias
    a = proprias.acervo()
    servico = i['tipo'] == 'servico'
    tabela = a['comps'] if servico else a['insumos']
    cod_de = proprias.cod_comp if servico else proprias.cod_ins
    origem = None
    if i['base'] == proprias.BASE:
        try:
            origem = tabela.get(proprias.id_de(i['codigo'], 'P' if servico else 'I'))
        except HTTPException:
            origem = None
    cand = [x for x in tabela.values() if (x.get('base_id') or 1) in pro]
    ordem = {bid: k for k, bid in enumerate(pro)}
    cand.sort(key=lambda x: (ordem.get(x.get('base_id') or 1, 99), x['id']))
    if origem and origem.get('codigo_origem'):
        for x in cand:
            if x.get('codigo_origem') == origem['codigo_origem']:
                return proprias.BASE, cod_de(x['id'])
    if servico and i['base'] in OFICIAIS:
        for x in cand:
            if x.get('origem_base') == i['base'] and str(x.get('origem_codigo') or '').lstrip('0') == str(i['codigo']).lstrip('0'):
                return proprias.BASE, cod_de(x['id'])
    chave = _chave_desc(i['descricao'], i['unidade'])
    for x in cand:
        if _chave_desc(x['descricao'], x['unidade']) == chave:
            return proprias.BASE, cod_de(x['id'])
    if servico and origem and origem.get('origem_base') in ofi and origem.get('origem_codigo'):
        return origem['origem_base'], origem['origem_codigo']
    for base in ofi:
        m = mes_para_base(b, base, ref)
        sql = ('SELECT codigo, descricao, unidade FROM servico WHERE base = ? AND referencia = ? AND lower(unidade) = lower(?)' if servico else
               'SELECT codigo, descricao, unidade FROM insumo WHERE base = ? AND referencia = ? AND lower(unidade) = lower(?)')
        for r in b.execute(sql, (base, m, i['unidade'] or '')).fetchall():
            if _chave_desc(r['descricao'], r['unidade']) == chave:
                return base, r['codigo']
    return None


@router.post('/orcamentos/{oid}/bases')
def trocar_bases(oid: int, d: TrocaBases):
    """Grava as bases vigentes do orçamento. Os itens que vêm de uma base desmarcada são procurados nas bases marcadas
    (veja `_substituto`) e passam a vir de lá, com o preço de lá; os que não forem achados ficam como estão.
    Com `simular`, só diz o que mudaria."""
    import proprias
    marcadas = [x.strip() for x in (d.bases or '').split(',') if x.strip()]
    ofi = [x for x in marcadas if x in OFICIAIS]
    pro = [int(x[1:]) for x in marcadas if x[:1] == 'P' and x[1:].isdigit()]
    with orc() as c:
        o = calcular(c, oid)
    trocas, faltam = [], []
    if marcadas:
        a = proprias.acervo()
        with _base_conn() as b:
            for e in o['etapas']:
                for i in e['itens']:
                    if i['base'] == proprias.BASE:
                        try:
                            x = (a['comps'] if i['tipo'] == 'servico' else a['insumos']).get(proprias.id_de(i['codigo'], 'P' if i['tipo'] == 'servico' else 'I'))
                        except HTTPException:
                            x = None
                        if x and (x.get('base_id') or 1) in pro:
                            continue
                    elif i['base'] in ofi:
                        continue
                    de = {'numero': i['numero'], 'descricao': i['descricao'], 'base': i['base'], 'codigo': i['codigo'],
                          'codigo_exib': _exib(i['base'], i['codigo']), 'base_nome': i.get('base_nome') or i['base']}
                    alvo = _substituto(b, i, ofi, pro, o['referencia'])
                    p = preco_na_base(i['tipo'], alvo[0], alvo[1], o['referencia']) if alvo else None
                    if not p or p['preco'] is None:
                        faltam.append(de)
                        continue
                    trocas.append(de | {'id': i['id'], 'para_base': alvo[0], 'para_codigo': p['codigo'], 'para_exib': _exib(alvo[0], p['codigo']),
                                        'para_base_nome': proprias.base_do_codigo(p['codigo']) if alvo[0] == proprias.BASE else alvo[0],
                                        'para_descricao': p['descricao'], 'para_unidade': p['unidade'], 'preco': p['preco'], 'referencia': p['referencia']})
    if d.simular:
        return {'trocas': trocas, 'faltam': faltam}
    with orc() as c:
        for t in trocas:
            c.execute('UPDATE item SET base = ?, codigo = ?, descricao = ?, unidade = ?, custo_unit = ?, referencia = ? WHERE id = ?',
                      (t['para_base'], t['para_codigo'], t['para_descricao'], t['para_unidade'], t['preco'], t['referencia'], t['id']))
        c.execute('UPDATE orcamento SET bases = ?, atualizado_em = ? WHERE id = ?', (','.join(marcadas), agora(), oid))
        return calcular(c, oid) | {'trocas': trocas, 'faltam': faltam}


@router.patch('/itens/{iid}')
def editar_item(iid: int, d: EdicaoItem):
    with orc() as c:
        i = c.execute('SELECT * FROM item WHERE id = ?', (iid,)).fetchone()
        if not i:
            raise HTTPException(404, 'Item não encontrado.')
        if d.quantidade is not None:
            c.execute('UPDATE item SET quantidade = ? WHERE id = ?', (d.quantidade, iid))
        if d.prazo_dias is not None:
            c.execute('UPDATE item SET prazo_dias = ? WHERE id = ?', (d.prazo_dias or None, iid))
        if d.equipe_prof is not None:
            eq = {}
            for k, v in d.equipe_prof.items():
                if not (0 <= v <= 10000) or len(k) > 80:
                    raise HTTPException(422, 'Equipe inválida: informe de 0 a 10.000 pessoas por profissional.')
                if v:
                    eq[k] = v
            c.execute('UPDATE item SET equipe_prof = ? WHERE id = ?', (json.dumps(eq, ensure_ascii=False) if eq else '', iid))
        if d.modo_equipe is not None:
            c.execute('UPDATE item SET modo_equipe = ? WHERE id = ?', ('equipe' if d.modo_equipe == 'equipe' else '', iid))
        if d.indice_prof is not None:
            try:
                ind = json.loads(i['indice_prof'] or '{}')
            except ValueError:
                ind = {}
            for k, v in d.indice_prof.items():
                if not (0 <= v <= 100000) or len(k) > 80:
                    raise HTTPException(422, 'Índice inválido: informe as horas por unidade, de 0 a 100.000.')
                if v:
                    ind[k] = v
                else:
                    ind.pop(k, None)  # 0 volta ao índice da composição
            c.execute('UPDATE item SET indice_prof = ? WHERE id = ?', (json.dumps(ind, ensure_ascii=False) if ind else '', iid))
        if d.etapa_id is not None and d.etapa_id != i['etapa_id']:
            if not c.execute('SELECT 1 FROM etapa WHERE id = ? AND orcamento_id = ?', (d.etapa_id, i['orcamento_id'])).fetchone():
                raise HTTPException(404, 'Etapa não encontrada neste orçamento.')
            ordem = c.execute('SELECT COALESCE(MAX(ordem), 0) + 1 FROM item WHERE etapa_id = ?', (d.etapa_id,)).fetchone()[0]
            c.execute('UPDATE item SET etapa_id = ?, ordem = ? WHERE id = ?', (d.etapa_id, ordem, iid))
        c.execute('UPDATE orcamento SET atualizado_em = ? WHERE id = ?', (agora(), i['orcamento_id']))
        return calcular(c, i['orcamento_id'])


@router.post('/itens/{iid}/mover')
def mover_item(iid: int, direcao: Literal['cima', 'baixo']):
    with orc() as c:
        i = c.execute('SELECT * FROM item WHERE id = ?', (iid,)).fetchone()
        if not i:
            raise HTTPException(404, 'Item não encontrado.')
        lista = [r['id'] for r in c.execute('SELECT id FROM item WHERE etapa_id = ? ORDER BY ordem, id', (i['etapa_id'],))]
        k = lista.index(iid); j = k - 1 if direcao == 'cima' else k + 1
        if 0 <= j < len(lista):
            lista[k], lista[j] = lista[j], lista[k]
            for n, x in enumerate(lista, 1):
                c.execute('UPDATE item SET ordem = ? WHERE id = ?', (n, x))
        return calcular(c, i['orcamento_id'])


@router.delete('/itens/{iid}')
def excluir_item(iid: int):
    with orc() as c:
        i = c.execute('SELECT * FROM item WHERE id = ?', (iid,)).fetchone()
        if not i:
            raise HTTPException(404, 'Item não encontrado.')
        c.execute('DELETE FROM item WHERE id = ?', (iid,))
        c.execute('UPDATE orcamento SET atualizado_em = ? WHERE id = ?', (agora(), i['orcamento_id']))
        return calcular(c, i['orcamento_id']) | {'desfazer': {'tipo': 'item', 'etapas': [], 'itens': [dict(i)]}}


# ---------- arrastar: põe o item ou a etapa numa posição exata ----------
def _renumerar(c, tabela, ids):
    for n, x in enumerate(ids, 1):
        c.execute(f'UPDATE {tabela} SET ordem = ? WHERE id = ?', (n, x))


@router.post('/itens/{iid}/posicionar')
def posicionar_item(iid: int, etapa_id: int, posicao: int = Query(ge=0)):
    """Move o item para a etapa `etapa_id`, na posição `posicao` (0 = primeiro)."""
    with orc() as c:
        i = c.execute('SELECT * FROM item WHERE id = ?', (iid,)).fetchone()
        if not i:
            raise HTTPException(404, 'Item não encontrado.')
        if not c.execute('SELECT 1 FROM etapa WHERE id = ? AND orcamento_id = ?', (etapa_id, i['orcamento_id'])).fetchone():
            raise HTTPException(404, 'Etapa não encontrada neste orçamento.')
        destino = [r['id'] for r in c.execute('SELECT id FROM item WHERE etapa_id = ? AND id <> ? ORDER BY ordem, id', (etapa_id, iid))]
        destino.insert(min(posicao, len(destino)), iid)
        c.execute('UPDATE item SET etapa_id = ? WHERE id = ?', (etapa_id, iid))
        _renumerar(c, 'item', destino)
        if etapa_id != i['etapa_id']:
            _renumerar(c, 'item', [r['id'] for r in c.execute('SELECT id FROM item WHERE etapa_id = ? ORDER BY ordem, id', (i['etapa_id'],))])
        c.execute('UPDATE orcamento SET atualizado_em = ? WHERE id = ?', (agora(), i['orcamento_id']))
        return calcular(c, i['orcamento_id'])


@router.post('/etapas/{eid}/posicionar')
def posicionar_etapa(eid: int, posicao: int = Query(ge=0)):
    with orc() as c:
        e = c.execute('SELECT * FROM etapa WHERE id = ?', (eid,)).fetchone()
        if not e:
            raise HTTPException(404, 'Etapa não encontrada.')
        lista = [x for x in _irmas(c, e) if x != eid]
        lista.insert(min(posicao, len(lista)), eid)
        _reordenar_irmas(c, e, lista)
        c.execute('UPDATE orcamento SET atualizado_em = ? WHERE id = ?', (agora(), e['orcamento_id']))
        return calcular(c, e['orcamento_id'])


# ---------- desfazer uma exclusão ----------
class Desfazer(BaseModel):
    tipo: Literal['item', 'etapa', 'orcamento']
    orcamento: Optional[dict] = None
    etapas: list[dict] = []
    itens: list[dict] = []


COLUNAS = {
    'orcamento': ('id', 'nome', 'cliente', 'local', 'referencia', 'bdi', 'observacoes', 'criado_em', 'atualizado_em', 'sem_complementares', 'bdi_no_total', 'bases'),
    'etapa': ('id', 'orcamento_id', 'ordem', 'titulo', 'pai_id'),
    'item': ('id', 'orcamento_id', 'etapa_id', 'ordem', 'tipo', 'base', 'codigo', 'descricao', 'unidade', 'quantidade', 'custo_unit', 'referencia'),
}


def _reinserir(c, tabela, linha):
    """Recoloca a linha com o mesmo id; se o id já foi reaproveitado, entra com um novo. Devolve o id final."""
    cols = [k for k in COLUNAS[tabela] if k in linha]
    if c.execute(f'SELECT 1 FROM {tabela} WHERE id = ?', (linha.get('id'),)).fetchone():
        cols.remove('id')
    cur = c.execute(f"INSERT INTO {tabela} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})", [linha[k] for k in cols])
    if 'id' in cols:
        c.ajustar_sequencia(tabela)
    return cur.lastrowid


@router.post('/restaurar', status_code=201)
def restaurar(d: Desfazer):
    """Devolve ao orçamento o que a última exclusão tirou (o corpo é o `desfazer` que a exclusão retornou)."""
    try:
        with orc() as c:
            oid = None
            if d.tipo == 'orcamento':
                if not d.orcamento:
                    raise HTTPException(422, 'Faltam os dados do orçamento.')
                oid = _reinserir(c, 'orcamento', d.orcamento)
            mapa = {}
            for e in _maes_primeiro(d.etapas):
                e = dict(e)
                if oid is not None:
                    e['orcamento_id'] = oid
                if e.get('pai_id') is not None:
                    e['pai_id'] = mapa.get(e['pai_id'], e['pai_id'])
                if not c.execute('SELECT 1 FROM orcamento WHERE id = ?', (e.get('orcamento_id'),)).fetchone():
                    raise HTTPException(404, 'O orçamento não existe mais.')
                mapa[e.get('id')] = _reinserir(c, 'etapa', e)
                oid = oid or e['orcamento_id']
            for i in d.itens:
                i = dict(i)
                if d.tipo == 'orcamento':
                    i['orcamento_id'] = oid
                i['etapa_id'] = mapa.get(i.get('etapa_id'), i.get('etapa_id'))
                if not c.execute('SELECT 1 FROM etapa WHERE id = ? AND orcamento_id = ?', (i['etapa_id'], i.get('orcamento_id'))).fetchone():
                    raise HTTPException(404, 'A etapa deste item não existe mais.')
                _reinserir(c, 'item', i)
                oid = oid or i['orcamento_id']
            if oid is None:
                raise HTTPException(422, 'Nada para restaurar.')
            c.execute('UPDATE orcamento SET atualizado_em = ? WHERE id = ?', (agora(), oid))
            return calcular(c, oid)
    except (*banco_orc.ErroIntegridade, KeyError, TypeError):
        raise HTTPException(422, 'Não foi possível desfazer: os dados não conferem.')


def _simular(c, oid, ref=None):
    import proprias
    with proprias.sessao(c):
        return _simular_itens(c, oid, ref)


def _simular_itens(c, oid, ref=None):
    o = calcular(c, oid)
    with _base_conn() as b:
        ref = ref or ref_atual(b)['id']
        if not b.execute('SELECT 1 FROM referencia WHERE id = ?', (ref,)).fetchone():
            raise HTTPException(404, f'A referência {ref} não está carregada.')
    fator = 1.0 if o['bdi_no_total'] else 1 + o['bdi'] / 100
    linhas, sem = [], []
    novo_total = 0.0
    for e in o['etapas']:
        for i in e['itens']:
            p = preco_na_base(i['tipo'], i['base'], i['codigo'], ref)
            if not p or p['preco'] is None:
                sem.append({'id': i['id'], 'numero': i['numero'], 'codigo': i['codigo'], 'base': i['base'], 'descricao': i['descricao'],
                            'motivo': 'saiu da base' if not p else 'sem preço na nova referência'})
                novo_total += i['total']
                continue
            efetivo = p['preco']
            if o['sem_complementares']:
                efetivo = r2(p['preco'] - min(complementares(i['tipo'], i['base'], i['codigo'], p['referencia'], p['descricao'], p['preco']), p['preco']))
            nt = r2(i['quantidade'] * (efetivo if fator == 1 else r2(efetivo * fator)))
            novo_total += nt
            linhas.append({'id': i['id'], 'numero': i['numero'], 'tipo': i['tipo'], 'codigo': i['codigo'], 'base': i['base'], 'descricao': i['descricao'],
                           'unidade': i['unidade'], 'quantidade': i['quantidade'], 'de_referencia': i['referencia'], 'para_referencia': p['referencia'],
                           'custo_unit_antes': i['custo_unit'], 'custo_unit_depois': efetivo, 'custo_gravar': p['preco'],
                           'total_antes': i['total'], 'total_depois': nt,
                           'variacao': (efetivo / i['custo_unit'] - 1) if i['custo_unit'] else None})
    linhas.sort(key=lambda l: -abs(l['total_depois'] - l['total_antes']))
    if o['bdi_no_total']:  # os itens foram somados a custo: o BDI entra uma vez sobre a soma
        novo_total = r2(novo_total) + r2(r2(novo_total) * o['bdi'] / 100)
    return {'referencia': ref, 'total_antes': o['total'], 'total_depois': r2(novo_total),
            'variacao': (novo_total / o['total'] - 1) if o['total'] else None, 'itens': linhas, 'sem_preco': sem}


@router.get('/orcamentos/{oid}/atualizacao')
def simular_atualizacao(oid: int, referencia: Optional[str] = None):
    """Mostra quanto o orçamento muda se os preços forem levados para outra referência (padrão: a mais recente)."""
    with orc() as c:
        return _simular(c, oid, referencia)


@router.post('/orcamentos/{oid}/atualizar')
def atualizar(oid: int, referencia: Optional[str] = None):
    """Leva os custos unitários para a referência escolhida. Itens que saíram da base ficam com o preço antigo."""
    with orc() as c:
        sim = _simular(c, oid, referencia)
        ref = sim['referencia']
        for l in sim['itens']:
            # cada item fica com o mês de onde veio o preço dele (a base pode não ter o mês pedido: usa o mais próximo dela)
            c.execute('UPDATE item SET custo_unit = ?, referencia = ? WHERE id = ?', (l['custo_gravar'], l['para_referencia'], l['id']))
        c.execute('UPDATE orcamento SET referencia = ?, atualizado_em = ? WHERE id = ?', (ref, agora(), oid))
        o = calcular(c, oid)
        o['atualizacao'] = {'referencia': ref, 'total_antes': sim['total_antes'], 'itens_atualizados': len(sim['itens']),
                            'sem_preco': sim['sem_preco']}
        return o


@router.get('/orcamentos/{oid}/abc')
def curva_abc(oid: int, tipo: Literal['servicos', 'insumos'] = 'servicos', so_material: bool = False):
    with orc() as c:
        o = calcular(c, oid)
    if tipo == 'servicos':
        linhas = abc_servicos(o)
        return {'tipo': tipo, 'total': o['total'], 'linhas': linhas, 'resumo': resumo_abc(linhas, 'total')}
    linhas = abc_insumos(o)
    if so_material:  # curva ABC de materiais: só os insumos de material, com as classes refeitas entre eles
        # (os encargos complementares da mão de obra, como alimentação e EPI, vêm como material nas bases: ficam de fora)
        linhas = classificar([l for l in linhas if l['secao'] == 'MATERIAL' and not eh_complementar(l['descricao'])], 'custo_total')
    soma = r2(sum(l['custo_total'] for l in linhas))
    return {'tipo': tipo, 'total': soma, 'custo_direto': o['custo_total'], 'linhas': linhas, 'resumo': resumo_abc(linhas, 'custo_total')}


# ---------- exportação ----------
AZUL = '1D5C8C'


def _cab(ws, linha, nomes, larguras):
    for j, (n, w) in enumerate(zip(nomes, larguras), 1):
        cel = ws.cell(row=linha, column=j, value=n)
        cel.font = Font(bold=True, color='FFFFFF'); cel.fill = PatternFill('solid', fgColor=AZUL)
        cel.alignment = Alignment(vertical='center', wrap_text=True)
        ws.column_dimensions[get_column_letter(j)].width = w


def _exib(base, codigo):
    if base != 'PROPRIA':
        return codigo
    import proprias
    return proprias.exibir(codigo)


@router.get('/orcamentos/{oid}/exportar.xlsx')
def exportar(oid: int):
    with orc() as c:
        o = calcular(c, oid)
    import proprias
    wb = Workbook()
    ws = wb.active; ws.title = 'Orçamento'
    ws['A1'] = o['nome']; ws['A1'].font = Font(bold=True, size=14)
    ws['A2'] = f"Cliente: {o['cliente'] or '-'}    Local: {o['local'] or '-'}"
    ws['A3'] = f"Data-base: {o['referencia_descricao']} (ORSE e SINAPI, CEHOP/SE)"
    ws['G2'] = 'BDI'; ws['G2'].font = Font(bold=True)
    ws['H2'] = o['bdi'] / 100; ws['H2'].number_format = '0.00%'; ws['H2'].font = Font(bold=True, color=AZUL)
    no_total = o['bdi_no_total']
    _cab(ws, 5, ['Item', 'Código', 'Base', 'Descrição', 'Un.', 'Quant.', 'Custo unit. (R$)',
                 'Preço unit. sem BDI (R$)' if no_total else 'Preço unit. c/ BDI (R$)', 'Total sem BDI (R$)' if no_total else 'Total (R$)'],
         [7, 9, 8, 70, 6, 11, 14, 15, 16])
    linha = 6
    linhas_etapa = []  # linhas das células construtivas (o total geral soma estas)
    cel_total, proprios_de, filhas_de, linha_de = {}, {}, {}, {}
    for e in o['etapas']:
        nivel = e['nivel']
        if nivel == 1 and linhas_etapa:
            linha += 1  # linha em branco entre células construtivas
        ini = linha
        ws.cell(row=linha, column=1, value=e['numero']).font = Font(bold=True)
        ws.cell(row=linha, column=4, value=('   ' * (nivel - 1)) + e['titulo']).font = Font(bold=True, italic=nivel == 3)
        tot_cel = ws.cell(row=linha, column=9); tot_cel.font = Font(bold=True); tot_cel.number_format = '#,##0.00'
        for j in range(1, 10):
            ws.cell(row=linha, column=j).fill = PatternFill('solid', fgColor={1: 'E3EDF5', 2: 'EDF2F7', 3: 'F6F8FA'}[min(nivel, 3)])
        linha += 1
        for i in e['itens']:
            ws.cell(row=linha, column=1, value=i['numero'])
            if i['base'] != 'PROPRIA':  # item próprio: sem código, só "BASE PRÓPRIA"
                ws.cell(row=linha, column=2, value=i.get('codigo_exib') or i['codigo'])
                ws.cell(row=linha, column=3, value=i['base'])
            else:
                ws.cell(row=linha, column=3, value='BASE PRÓPRIA')
            ws.cell(row=linha, column=4, value=i['descricao']).alignment = Alignment(wrap_text=True, vertical='top')
            ws.cell(row=linha, column=5, value=i['unidade'])
            ws.cell(row=linha, column=6, value=i['quantidade']).number_format = '#,##0.00'
            ws.cell(row=linha, column=7, value=i['custo_unit']).number_format = '#,##0.00'
            ws.cell(row=linha, column=8, value=f'=G{linha}' if no_total else f'=ROUND(G{linha}*(1+$H$2),2)').number_format = '#,##0.00'
            ws.cell(row=linha, column=9, value=f'=ROUND(F{linha}*H{linha},2)').number_format = '#,##0.00'
            linha += 1
        cel_total[e['id']], linha_de[e['id']] = tot_cel, ini
        proprios_de[e['id']] = f'SUM(I{ini + 1}:I{linha - 1})' if linha - 1 > ini else '0'
        filhas_de.setdefault(e.get('pai_id'), []).append(e['id'])
        if nivel == 1:
            linhas_etapa.append(ini)
    # o total de cada nível: os itens dele mais os totais do que está dentro
    for eid, cel in cel_total.items():
        cel.value = '=' + '+'.join([proprios_de[eid]] + [f'I{linha_de[f]}' for f in filhas_de.get(eid, [])])
    linha += 1
    soma_etapas = '+'.join(f'I{x}' for x in linhas_etapa) or '0'
    ws.cell(row=linha, column=8, value='Custo direto').font = Font(bold=True)
    ws.cell(row=linha, column=9, value=f'=SUMPRODUCT(F6:F{linha - 1},G6:G{linha - 1})').number_format = '#,##0.00'
    ws.cell(row=linha + 1, column=8, value='BDI').font = Font(bold=True)
    ws.cell(row=linha + 1, column=9, value=f'=I{linha + 2}-I{linha}').number_format = '#,##0.00'
    ws.cell(row=linha + 2, column=8, value='Total geral').font = Font(bold=True, size=12)
    if no_total:  # BDI uma vez sobre o custo direto (a soma das etapas, que estão a custo)
        ws.cell(row=linha, column=9, value=f'={soma_etapas}')
        ws.cell(row=linha + 1, column=9, value=f'=ROUND(I{linha}*$H$2,2)')
    t = ws.cell(row=linha + 2, column=9, value=f'=I{linha}+I{linha + 1}' if no_total else f'={soma_etapas}'); t.number_format = '#,##0.00'; t.font = Font(bold=True, size=12)
    ws.cell(row=linha + 4, column=1, value=('BDI aplicado uma única vez sobre o custo direto total; itens e etapas estão a custo, sem BDI. Altere o BDI na célula H2.'
                                              if no_total else 'Preço unitário com BDI e total por item arredondados em 2 casas. Altere o BDI na célula H2.')).font = Font(color='5B6875', size=9)
    if o['sem_complementares']:
        valor = f"{o['complementares']:,.2f}".replace(',', 'X').replace('.', ',').replace('X', '.')
        ws.cell(row=linha + 5, column=1, value='Custos unitários sem os encargos complementares da mão de obra (alimentação, transporte, EPI, ferramentas, '
                f'exames, seguro e capacitação). Valor desconsiderado no custo direto: R$ {valor}, a lançar nos custos indiretos.').font = Font(color='5B6875', size=9)
    ws.freeze_panes = 'A6'

    for nome, tipo, chave in (('Curva ABC serviços', 'servicos', 'total'), ('Curva ABC insumos', 'insumos', 'custo_total')):
        abc = curva_abc(oid, tipo)
        s = wb.create_sheet(nome)
        s['A1'] = f"{nome} — {o['nome']}"; s['A1'].font = Font(bold=True, size=13)
        s['A2'] = ('Valores com BDI.' if tipo == 'servicos' else 'Custo direto, sem BDI, com as composições desmontadas até o insumo.') + \
            f' Classe A até {LIMITE_A:.0%} do valor acumulado, B até {LIMITE_B:.0%}, C o restante.'
        cab = ['Pos.', 'Código', 'Base', 'Descrição', 'Un.', 'Quant.', 'Unit. (R$)', 'Total (R$)', '%', '% acum.', 'Classe']
        _cab(s, 4, cab, [6, 9, 8, 66, 6, 13, 13, 15, 8, 9, 7])
        for k, l in enumerate(abc['linhas'], 5):
            unit = l.get('preco_unit', l.get('custo_unit'))
            propria = l['base'] == 'PROPRIA'
            vals = [l['posicao'], None if propria else _exib(l['base'], l['codigo']), 'BASE PRÓPRIA' if propria else l['base'], l['descricao'], l['unidade'], l['quantidade'], unit, l[chave],
                    l['percentual'], l['acumulado'], l['classe']]
            for j, v in enumerate(vals, 1):
                cel = s.cell(row=k, column=j, value=v)
                if j in (6,): cel.number_format = '#,##0.0000'
                if j in (7, 8): cel.number_format = '#,##0.00'
                if j in (9, 10): cel.number_format = '0.00%'
        s.freeze_panes = 'A5'
    buf = io.BytesIO(); wb.save(buf); buf.seek(0)
    return StreamingResponse(buf, media_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                             headers={'Content-Disposition': disposicao(f"orcamento_{o['nome']}.xlsx")})


def disposicao(nome):
    """Cabeçalho de download que aceita acentos no nome (RFC 6266): versão sem acento para navegadores antigos + nome em UTF-8."""
    from urllib.parse import quote
    import unicodedata
    limpo = ''.join(ch if ch.isalnum() or ch in '-_.' else '_' for ch in nome)[:80]
    ascii_ = unicodedata.normalize('NFKD', limpo).encode('ascii', 'ignore').decode() or 'arquivo'
    return f"attachment; filename=\"{ascii_}\"; filename*=UTF-8''{quote(limpo)}"
