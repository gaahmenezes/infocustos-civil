"""Primeiro nível das composições da ORSE (relatório de composições SINTÉTICO da CEHOP) no banco do mês.

Uso:
  pdftotext -layout <ORSE Sintético AAAA-MM.pdf> tmp/sint.txt
  python3 extratores/parse_composicoes.py tmp/sint.txt tmp/sint.json ORSE
  python3 extratores/orse_sintetico.py tmp/sint.json dados/orse_sinapi_AAAA-MM.sqlite

O relatório analítico (o de sempre) traz cada composição aberta até o insumo: é o que vale para as contas
(orçamento, curva ABC, mão de obra). O sintético traz a composição como a CEHOP publica, com as composições
auxiliares numa linha cada; ele vai para a tabela composicao_sintetica e serve só para mostrar.

Conferência, composição por composição: o total do resumo do sintético tem de ser o custo do banco do mês, e a soma
das linhas tem de fechar com ele (até 1%, o arredondamento de cada linha no relatório). A que não passar fica sem o
primeiro nível e a tela mostra só a relação detalhada, como antes.
Mão de obra: o sintético imprime o custo unitário sem o encargo social e o total com ele; gravamos o unitário com o
encargo, o mesmo do analítico (como na SINAPI). O nome de cada item vem do cadastro do mês.
"""
import json
import sqlite3
import sys

SQL = """CREATE TABLE IF NOT EXISTS composicao_sintetica (composicao_base TEXT, composicao TEXT, referencia TEXT, ordem INTEGER,
    secao TEXT, base TEXT, codigo TEXT, eh_servico INTEGER, descricao TEXT, unidade TEXT, qtd REAL, custo_unit REAL, custo_total REAL,
    PRIMARY KEY (composicao_base, composicao, referencia, ordem))"""


def main():
    origem, destino = sys.argv[1], sys.argv[2]
    comps = json.load(open(origem, encoding='utf-8'))
    c = sqlite3.connect(destino)
    c.row_factory = sqlite3.Row
    ref = c.execute('SELECT id FROM referencia').fetchone()[0]
    banco = {r['codigo']: r for r in c.execute("SELECT codigo, modelo, custo_total FROM composicao WHERE base = 'ORSE' AND referencia = ?", (ref,))}
    # o mesmo código pode ser de um insumo e de um serviço diferentes: o nome vem da tabela do tipo do item
    nomes = {t: {(r['base'], r['codigo']): r['descricao'] for r in c.execute(f'SELECT base, codigo, descricao FROM {t} WHERE referencia = ?', (ref,))}
             for t in ('insumo', 'servico')}
    trocados = 0
    # custo da mão de obra com encargo, como no analítico (o sintético imprime o unitário sem o encargo)
    mo = {(r['composicao'], r['base'], r['codigo']): r['custo_unit'] for r in c.execute(
        "SELECT composicao, base, codigo, custo_unit FROM composicao_item WHERE composicao_base = 'ORSE' AND referencia = ? AND secao = 'MAO_DE_OBRA'", (ref,))}
    c.execute('DROP TABLE IF EXISTS composicao_sintetica')
    c.execute(SQL)
    gravadas, fora = 0, []
    for k in comps:
        b = banco.get(k['codigo'])
        if not b:
            fora.append((k['codigo'], 'não está no banco do mês')); continue
        if k['tipo'] != 'SINTETICA':
            continue  # padrão DNIT: o relatório é o mesmo nos dois (fica como está)
        itens = k['itens']
        tot = (k.get('resumo') or {}).get('total')
        soma = sum(i.get('custo_total') or 0 for i in itens)
        custo = b['custo_total'] or 0
        if not itens:
            fora.append((k['codigo'], 'sem itens lidos')); continue
        if tot is None or abs(tot - custo) > 0.011:
            fora.append((k['codigo'], f'total {tot} diferente do banco {custo:.2f}')); continue
        if abs(soma - custo) > max(0.05, 0.01 * custo):
            fora.append((k['codigo'], f'linhas somam {soma:.2f}, custo {custo:.2f}')); continue
        for n, i in enumerate(itens, 1):
            q, cu, ct = i.get('qtd'), i.get('custo_unit'), i.get('custo_total')
            if i['secao'] == 'MAO_DE_OBRA' and q and ct is not None:
                cu = mo.get((k['codigo'], i['base'], i['codigo'])) or round(ct / q, 2)  # com o encargo social
            # o nome cadastrado (o relatório parte palavras na quebra de linha); sem cadastro, o texto do relatório
            texto = ' '.join((i.get('descricao') or '').split())
            desc = nomes['servico' if i['secao'] == 'SERVICO_AUXILIAR' else 'insumo'].get((i['base'], i['codigo']))
            if not desc or (texto and ''.join(desc.lower().split())[:20] != ''.join(texto.lower().split())[:20]):
                trocados += bool(desc); desc = texto or desc or ''  # cadastro com outro nome: fica o do relatório
            c.execute('INSERT INTO composicao_sintetica VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
                      ('ORSE', k['codigo'], ref, n, i['secao'], i['base'], i['codigo'], int(i['secao'] == 'SERVICO_AUXILIAR'),
                       desc, i.get('unidade') or '', q, cu, ct))
        gravadas += 1
    c.commit()
    c.execute('VACUUM')
    c.close()
    print(f'{ref}: primeiro nível gravado em {gravadas} composições; {len(fora)} ficaram só com o analítico; '
          f'{trocados} itens com o nome do relatório (o cadastro tem outro)')
    for cod, motivo in fora[:30]:
        print(f'  {cod}: {motivo}')


if __name__ == '__main__':
    main()
