"""
Robô Curador do Estudativa
==========================

Uma vez por semana (terça, 19h de Brasília — disparado pelo GitHub Actions,
veja .github/workflows/curador-semanal.yml), o robô:

1. Junta os dados da semana que o servidor já guarda:
   - partidas criadas (jogos_partidas) e o desempenho por questão
     (resultados_partidas — acertos/erros, anônimo);
   - perguntas que os alunos fizeram à Estudativa IA (ia_perguntas);
   - pendências do painel (mapas mentais e perguntas de professores);
   - lacunas do banco de questões (temas com poucas questões ou nunca jogados).
2. Pede à Estudativa IA (Groq) sugestões de conteúdo novo, com o motivo de
   cada uma. Se a Groq falhar ou não estiver configurada, monta sugestões
   por regras simples — o relatório sai do mesmo jeito.
3. Salva o relatório (relatorios_curador) e envia por Telegram e por e-mail.

Nada aqui publica conteúdo no site: o robô só observa e sugere.

Variáveis de ambiente (todas no Render, nunca no GitHub):
  CURADOR_TOKEN        senha que o agendador usa para chamar /api/curador/rodar
  TELEGRAM_BOT_TOKEN   chave do bot (dada pelo @BotFather)
  TELEGRAM_CHAT_ID     seu chat com o bot (o painel ajuda a descobrir)
  RESEND_API_KEY       chave do Resend (envio de e-mail por API)
  CURADOR_EMAIL_PARA   e-mail que recebe o relatório
  CURADOR_EMAIL_DE     (opcional) remetente; padrão: onboarding@resend.dev
  GROQ_API_KEY         já existe — é a mesma da Estudativa IA

Por que Resend e não Gmail direto? O plano gratuito do Render bloqueia as
portas de e-mail (SMTP). O Resend envia por HTTPS, que funciona normalmente.
"""

from __future__ import annotations

import asyncio
import html
import json
import os
import re
import time
from collections import Counter, defaultdict

import httpx

FMT = "%Y-%m-%dT%H:%M:%S"
BRASILIA_OFFSET = -3 * 3600  # o Brasil não tem horário de verão desde 2019

TIPOS_EMOJI = {
    "quiz": "🎯",
    "mapa mental": "🧠",
    "vídeo curto": "🎬",
    "video curto": "🎬",
    "jogo": "🎮",
    "resumo ativo": "📘",
    "revisão": "🔁",
    "revisao": "🔁",
}


# ---------------------------------------------------------------------------
# Utilidades
# ---------------------------------------------------------------------------
def _ts(segundos_atras: float) -> str:
    # Mesmo formato e mesmo relógio usados por save_record() em server.py.
    return time.strftime(FMT, time.localtime(time.time() - segundos_atras))


def _data_br(epoch: float) -> str:
    return time.strftime("%d/%m", time.gmtime(epoch + BRASILIA_OFFSET))


def _no_periodo(item: dict, inicio: str, fim: str | None = None) -> bool:
    c = item.get("criadoEm", "")
    return c >= inicio and (fim is None or c < fim)


def _pct(parte: int, total: int) -> int | None:
    return round(100 * parte / total) if total else None


def _emoji(tipo: str) -> str:
    return TIPOS_EMOJI.get((tipo or "").strip().lower(), "💡")


# ---------------------------------------------------------------------------
# 1. Coleta e análise
# ---------------------------------------------------------------------------
def coletar_dados(load_records, topics, dias: int = 7) -> dict:
    agora = time.time()
    inicio = _ts(dias * 86400)
    inicio_anterior = _ts(2 * dias * 86400)

    partidas_todas = load_records("jogos_partidas")
    partidas = [p for p in partidas_todas if _no_periodo(p, inicio)]
    partidas_anterior = [p for p in partidas_todas if _no_periodo(p, inicio_anterior, inicio)]

    resultados = [r for r in load_records("resultados_partidas") if _no_periodo(r, inicio)]

    ia_todas = [i for i in load_records("ia_perguntas") if _no_periodo(i, inicio)]
    alertas = sum(1 for i in ia_todas if i.get("alerta"))
    ia = [i for i in ia_todas if not i.get("alerta")]

    # --- desempenho por questão e por tema --------------------------------
    por_questao: dict[str, dict] = {}
    por_tema: dict[str, dict] = defaultdict(lambda: {"respostas": 0, "acertos": 0, "partidas": 0, "disciplina": ""})
    total_respostas = total_acertos = 0
    for r in resultados:
        tema = r.get("tema") or "?"
        t = por_tema[tema]
        t["partidas"] += 1
        t["disciplina"] = r.get("disciplina") or t["disciplina"]
        for q in r.get("questoes") or []:
            resp = int(q.get("responderam") or 0)
            ac = int(q.get("acertaram") or 0)
            total_respostas += resp
            total_acertos += ac
            t["respostas"] += resp
            t["acertos"] += ac
            chave = q.get("questao_id") or q.get("pergunta", "")[:80]
            if not chave:
                continue
            item = por_questao.setdefault(chave, {
                "tema": tema,
                "pergunta": q.get("pergunta", ""),
                "resposta_correta": q.get("resposta_correta", ""),
                "respostas": 0,
                "acertos": 0,
            })
            item["respostas"] += resp
            item["acertos"] += ac

    questoes_dificeis = sorted(
        (
            {**q, "acerto_pct": _pct(q["acertos"], q["respostas"])}
            for q in por_questao.values()
            if q["respostas"] >= 3 and q["acertos"] / q["respostas"] < 0.5
        ),
        key=lambda q: (q["acerto_pct"], -q["respostas"]),
    )[:8]

    temas_desempenho = sorted(
        (
            {"tema": nome, **v, "acerto_pct": _pct(v["acertos"], v["respostas"])}
            for nome, v in por_tema.items()
            if v["respostas"] > 0
        ),
        key=lambda t: t["acerto_pct"],
    )
    temas_faceis = [t for t in temas_desempenho if t["respostas"] >= 20 and t["acerto_pct"] >= 90]

    # --- temas mais jogados -------------------------------------------------
    jogados = Counter(p.get("tema") or "?" for p in partidas)

    # --- lacunas do banco de questões ---------------------------------------
    jogados_30d = {
        p.get("tema") for p in partidas_todas if _no_periodo(p, _ts(30 * 86400))
    }
    sem_questoes = []
    poucas_questoes = []
    nunca_jogados_historia = []
    for t in topics:
        n = len(t.get("questions") or [])
        info = {"tema": t.get("name"), "disciplina": t.get("disciplina", ""), "questoes": n}
        if n < 10:
            sem_questoes.append(info)
        elif n < 25:
            poucas_questoes.append(info)
        if t.get("disciplina") == "historia" and n >= 10 and t.get("name") not in jogados_30d:
            nunca_jogados_historia.append(t.get("name"))

    # --- pendências do painel ------------------------------------------------
    try:
        mapas_pendentes = sum(1 for m in load_records("mapas_mentais") if m.get("status") != "aprovado")
    except Exception:
        mapas_pendentes = 0
    try:
        contribuicoes_pendentes = len(load_records("contribuicoes_pendentes"))
    except Exception:
        contribuicoes_pendentes = 0

    return {
        "periodo": {
            "dias": dias,
            "inicio": _data_br(agora - dias * 86400),
            "fim": _data_br(agora),
        },
        "numeros": {
            "partidas": len(partidas),
            "partidas_semana_anterior": len(partidas_anterior),
            "partidas_com_resultado": len(resultados),
            "respostas_de_alunos": total_respostas,
            "acerto_medio_pct": _pct(total_acertos, total_respostas),
            "perguntas_ia": len(ia),
            "alertas_bem_estar": alertas,
            "mapas_pendentes": mapas_pendentes,
            "contribuicoes_pendentes": contribuicoes_pendentes,
        },
        "temas_mais_jogados": jogados.most_common(8),
        "temas_desempenho": temas_desempenho[:10],
        "temas_faceis": temas_faceis[:5],
        "questoes_dificeis": questoes_dificeis,
        "perguntas_ia": [str(i.get("pergunta", ""))[:150] for i in ia[:50]],
        "lacunas": {
            "sem_questoes_suficientes": sem_questoes[:10],
            "poucas_questoes": sorted(poucas_questoes, key=lambda x: x["questoes"])[:10],
            "historia_sem_partidas_30d": nunca_jogados_historia[:12],
        },
    }


# ---------------------------------------------------------------------------
# 1b. Tendências do Google
# ---------------------------------------------------------------------------
# O Google não tem uma API oficial e gratuita do Google Trends, então o robô
# usa duas fontes públicas, sem chave:
#   - "Em alta" do Google Trends no Brasil (feed RSS diário): o que o país
#     inteiro está buscando agora. A IA procura ganchos com História ali
#     (aniversários de eventos, descobertas arqueológicas, filmes, notícias).
#   - Sugestões de busca do Google (o autocompletar): para cada tema do site,
#     as buscas que as pessoas mais fazem ("revolução francesa resumo",
#     "o que foi o absolutismo"...). Mostra o que tem procura e com quais
#     palavras — ótimo para títulos de vídeos, mapas mentais e quizzes.
# Se o Google bloquear ou demorar, o relatório sai normalmente sem essa parte.

TRENDS_RSS = "https://trends.google.com/trending/rss?geo=BR"
AUTOCOMPLETE = "https://suggestqueries.google.com/complete/search"
BUSCAS_GERAIS = ["o que foi a", "o que foi o", "quem foi", "resumo de história", "história enem"]
NAVEGADOR = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"}


def _ler_rss_trends(xml_texto: str, limite: int = 20) -> list[dict]:
    import xml.etree.ElementTree as ET

    raiz = ET.fromstring(xml_texto)
    itens = []
    for item in raiz.iter("item"):
        termo = (item.findtext("title") or "").strip()
        if not termo:
            continue
        trafego = ""
        noticias = []
        for filho in item:
            tag = filho.tag.split("}")[-1]  # ignora o namespace "ht:"
            if tag == "approx_traffic":
                trafego = (filho.text or "").strip()
            elif tag == "news_item":
                for n in filho:
                    if n.tag.split("}")[-1] == "news_item_title" and n.text:
                        noticias.append(html.unescape(n.text.strip())[:140])
        itens.append({"termo": termo, "buscas": trafego, "noticias": noticias[:2]})
        if len(itens) >= limite:
            break
    return itens


def _ler_autocomplete(conteudo: bytes) -> list[str]:
    for codificacao in ("utf-8", "latin-1"):
        try:
            dados = json.loads(conteudo.decode(codificacao))
            return [str(s) for s in dados[1]][:8]
        except Exception:
            continue
    return []


def _termo_de_busca(nome: str) -> str:
    """Transforma o nome do tema no que uma pessoa digitaria no Google:
    'Era Napoleônica e Congresso de Viena' -> 'era napoleônica';
    'Revoluções Liberais (1820-1848)' -> 'revoluções liberais'."""
    n = re.sub(r"\(.*?\)", "", nome).split(":")[0]
    n = re.sub(r"\s+", " ", n).strip().lower()
    parte = re.split(r"\s+e\s+(?:a\s+|o\s+|da\s+|do\s+)?", n, maxsplit=1)[0]
    # Só encurta se a primeira parte ainda fizer sentido sozinha
    # ('história e memória' fica inteiro; 'hebreus, fenícios e persas' também).
    if "," in parte or len(parte.split()) < 2:
        return n
    return parte


def _temas_da_semana(topics, por_semana: int = 12) -> list[str]:
    """Escolhe até 12 temas de História por semana, em rodízio, para não
    fazer buscas demais de uma vez. Em poucas semanas todos são pesquisados."""
    nomes = list(dict.fromkeys(t.get("name") for t in topics if t.get("disciplina") == "historia" and t.get("name")))
    if len(nomes) <= por_semana:
        return nomes
    semana = int(time.time() // (7 * 86400))
    inicio = (semana * por_semana) % len(nomes)
    return (nomes + nomes)[inicio:inicio + por_semana]


async def buscar_tendencias(topics) -> dict:
    resultado = {"em_alta_brasil": [], "buscas_google": [], "erros": []}
    async with httpx.AsyncClient(timeout=15, headers=NAVEGADOR, follow_redirects=True) as client:
        try:
            r = await client.get(TRENDS_RSS)
            if r.status_code == 200:
                resultado["em_alta_brasil"] = _ler_rss_trends(r.text)
            else:
                resultado["erros"].append(f"Google Trends respondeu {r.status_code}")
        except Exception as e:
            resultado["erros"].append(f"Google Trends: {e!r}"[:160])

        consultas = []
        for nome in _temas_da_semana(topics):
            n = _termo_de_busca(nome)
            consultas += [(nome, n), (nome, f"{n} resumo")]
        consultas += [("geral", q) for q in BUSCAS_GERAIS]

        vistos = set()
        por_tema: dict[str, list[str]] = defaultdict(list)
        falhas = 0
        for tema, consulta in consultas:
            if falhas >= 3:  # o Google começou a bloquear: para por aqui
                resultado["erros"].append("Sugestões de busca do Google interrompidas (muitas recusas).")
                break
            try:
                r = await client.get(AUTOCOMPLETE, params={"client": "firefox", "hl": "pt-BR", "gl": "br", "ie": "utf-8", "oe": "utf-8", "q": consulta})
                if r.status_code != 200:
                    falhas += 1
                    continue
                for s in _ler_autocomplete(r.content):
                    s = s.strip().lower()
                    if s and s != consulta and s not in vistos:
                        vistos.add(s)
                        por_tema[tema].append(s)
            except Exception:
                falhas += 1
            await asyncio.sleep(0.4)  # educado com o Google

        resultado["buscas_google"] = [{"tema": t, "buscas": b[:10]} for t, b in por_tema.items() if b]
    return resultado


# ---------------------------------------------------------------------------
# 1c. Catálogo do site (o que JÁ existe publicado)
# ---------------------------------------------------------------------------
# O banco de questões do servidor (topics) nem sempre tem os mesmos nomes nem
# as mesmas quantidades das páginas do site. Por isso o robô lê também o
# catálogo público do site (js/data/catalogo-conteudo.json: quizzes com
# número de questões, mapas mentais e resumos ativos) e:
# - calcula as lacunas de questões com os números reais do site;
# - avisa a IA do que já existe;
# - descarta sugestões de algo que já está publicado (e lista no relatório).
import unicodedata

CATALOGO_URL = os.environ.get("CATALOGO_URL", "").strip() or "https://www.estudativa.com.br/js/data/catalogo-conteudo.json"
_PALAVRAS_VAZIAS = {
    "de", "da", "do", "das", "dos", "e", "a", "o", "as", "os", "em", "no", "na", "nos", "nas",
    "para", "com", "um", "uma", "resumo", "ativo", "mapa", "mental", "quiz", "revisao", "ano",
}

def _palavras(texto) -> set:
    t = unicodedata.normalize("NFKD", str(texto or "").lower())
    t = "".join(c for c in t if not unicodedata.combining(c))
    return {w for w in re.findall(r"[a-z0-9]+", t) if w not in _PALAVRAS_VAZIAS and len(w) > 1}

def _parecido(a, b) -> bool:
    ta, tb = _palavras(a), _palavras(b)
    if not ta or not tb:
        return False
    return len(ta & tb) / min(len(ta), len(tb)) >= 0.75

async def carregar_catalogo() -> dict:
    try:
        async with httpx.AsyncClient(timeout=15, headers=NAVEGADOR, follow_redirects=True) as client:
            r = await client.get(CATALOGO_URL)
        if r.status_code == 200:
            d = r.json()
            if isinstance(d, dict):
                return d
        print("Robô Curador: catálogo do site respondeu", r.status_code)
    except Exception as e:
        print("Robô Curador: catálogo do site indisponível:", repr(e))
    return {}

def _lacunas_pelo_site(dados: dict) -> None:
    quizzes = (dados.get("catalogo") or {}).get("quizzes") or []
    if not quizzes:
        return
    por_tema: dict[str, int] = {}
    for q in quizzes:
        nome = q.get("tema")
        n = int(q.get("questoes") or 0)
        if nome and n > por_tema.get(nome, -1):
            por_tema[nome] = n
    sem = [{"tema": t, "disciplina": "historia", "questoes": n} for t, n in por_tema.items() if n < 10]
    poucas = [{"tema": t, "disciplina": "historia", "questoes": n} for t, n in por_tema.items() if 10 <= n < 25]
    dados["lacunas"]["sem_questoes_suficientes"] = sorted(sem, key=lambda x: x["questoes"])[:10]
    dados["lacunas"]["poucas_questoes"] = sorted(poucas, key=lambda x: x["questoes"])[:10]
    dados["lacunas"]["fonte"] = "site"

def _resumo_catalogo(cat: dict) -> list:
    if not cat:
        return []
    nomes: list[str] = []
    for campo, chave in (("quizzes", "tema"), ("mapas_mentais", "titulo"), ("resumos_ativos", "titulo")):
        for item in cat.get(campo) or []:
            n = str(item.get(chave) or "")[:45]
            if n and n not in nomes:
                nomes.append(n)
    return nomes[:160]

def _ja_existe(s: dict, cat: dict) -> bool:
    tipo = str(s.get("tipo") or "").strip().lower()
    nomes = [s.get("tema"), s.get("titulo")]

    def achou(lista, campo, minimo=None) -> bool:
        for item in lista:
            if minimo is not None and int(item.get("questoes") or 0) < minimo:
                continue
            if any(n and _parecido(n, item.get(campo)) for n in nomes):
                return True
        return False

    if tipo == "quiz":
        return achou(cat.get("quizzes") or [], "tema", 20)
    if tipo == "mapa mental":
        return achou(cat.get("mapas_mentais") or [], "titulo")
    if tipo in ("resumo ativo", "revisão", "revisao"):
        return achou(cat.get("resumos_ativos") or [], "titulo")
    return False

def _sem_repetidos(res: dict | None, cat: dict) -> dict | None:
    if not res or not cat:
        return res
    novas, repetidas = [], []
    for s in res.get("sugestoes") or []:
        (repetidas if _ja_existe(s, cat) else novas).append(s)
    return {**res, "sugestoes": novas, "ja_existiam": [str(s.get("titulo", ""))[:80] for s in repetidas]}

# ---------------------------------------------------------------------------
# 2. Sugestões (IA com plano B)
# ---------------------------------------------------------------------------
PROMPT_SISTEMA = (
    "Você é o Robô Curador do Estudativa, uma plataforma brasileira de jogos, quizzes, "
    "mapas mentais e resumos para estudantes do Ensino Fundamental (6º ao 9º ano), com "
    "foco em História. Seu trabalho é ler os dados de uso da semana e sugerir ao professor "
    "dono do site QUAIS CONTEÚDOS NOVOS ele deve criar, sempre explicando o motivo com base "
    "nos números. Seja concreto e prático; escreva em português do Brasil, em tom direto e "
    "amigável. Nunca invente números: use só os dados recebidos. Se houver poucos dados, "
    "diga isso no resumo e apoie-se nas lacunas do banco de questões e nas perguntas à IA.\n\n"
    "Você também recebe TENDÊNCIAS DO GOOGLE:\n"
    "- em_alta_brasil: o que o Brasil inteiro está buscando agora (Google Trends). Quase tudo "
    "ali é futebol, celebridades e notícias sem relação com a escola: IGNORE o que não tiver "
    "ligação real com História. Só aponte um gancho quando a ligação for verdadeira e fácil de "
    "explicar (ex.: aniversário de um evento histórico, descoberta arqueológica, filme ou série "
    "de época, notícia de um país que permite explicar sua história). É melhor nenhum gancho do "
    "que um gancho forçado.\n"
    "- buscas_google: sugestões de busca do Google para os temas do site — mostram o que as "
    "pessoas realmente procuram e com quais palavras. Use para propor títulos e conteúdos que "
    "respondam a essas buscas.\n"
    "Inclua pelo menos 1 sugestão apoiada nas tendências do Google (marque origem \"google\"), "
    "se houver dados de tendências.\n\n"
    "REGRA IMPORTANTE: o campo catalogo_existente lista temas e títulos que JÁ EXISTEM publicados no site "
    "(quizzes, mapas mentais e resumos ativos). Nunca sugira criar algo que já aparece ali; prefira temas "
    "que não aparecem, ou um tipo de conteúdo que ainda falta para o tema. Em lacunas, os números de "
    "questões vêm do próprio site e são confiáveis.\n\n"
    "Responda SOMENTE com um JSON neste formato:\n"
    "{\n"
    '  "resumo": "2 ou 3 frases sobre a semana",\n'
    '  "temas_ia": [{"tema": "assunto que os alunos perguntaram à IA", "vezes": 3}],\n'
    '  "ganchos_google": [{"tendencia": "termo em alta", "conexao": "como ligar a um conteúdo de História"}],\n'
    '  "buscas_destaque": ["até 6 buscas do Google que merecem um conteúdo no site"],\n'
    '  "sugestoes": [\n'
    "    {\n"
    '      "tipo": "quiz | mapa mental | vídeo curto | jogo | resumo ativo | revisão",\n'
    '      "titulo": "título curto do conteúdo sugerido",\n'
    '      "tema": "tema relacionado",\n'
    '      "prioridade": "alta | média | baixa",\n'
    '      "origem": "dados do site | google",\n'
    '      "motivo": "por que, citando o dado",\n'
    '      "ideia": "como seria o conteúdo, em 1 ou 2 frases"\n'
    "    }\n"
    "  ]\n"
    "}\n"
    "Dê de 3 a 6 sugestões, da mais importante para a menos importante. Em temas_ia, agrupe "
    "as perguntas dos alunos por assunto (no máximo 6 assuntos); deixe a lista vazia se não "
    "houver perguntas. ganchos_google pode ficar vazio (no máximo 3)."
)


def _dados_para_ia(dados: dict) -> dict:
    """Versão enxuta dos dados para caber no limite gratuito da Groq."""
    d = json.loads(json.dumps(dados, ensure_ascii=False))
    for q in d.get("questoes_dificeis", []):
        q["pergunta"] = q["pergunta"][:160]
        q["resposta_correta"] = q["resposta_correta"][:100]
    tend = d.get("tendencias") or {}
    tend.pop("erros", None)
    d["catalogo_existente"] = _resumo_catalogo(dados.get("catalogo"))
    d.pop("catalogo", None)
    for t in tend.get("buscas_google", []):
        t["buscas"] = t["buscas"][:6]
    return d


async def sugerir_com_ia(dados: dict, groq_key: str | None, groq_model: str) -> dict | None:
    if not groq_key:
        return None
    try:
        async with httpx.AsyncClient(timeout=60) as client:
            resp = await client.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers={"Authorization": f"Bearer {groq_key}"},
                json={
                    "model": groq_model,
                    "temperature": 0.4,
                    "response_format": {"type": "json_object"},
                    "messages": [
                        {"role": "system", "content": PROMPT_SISTEMA},
                        {"role": "user", "content": "Dados da semana:\n" + json.dumps(_dados_para_ia(dados), ensure_ascii=False)},
                    ],
                },
            )
        if resp.status_code != 200:
            print("Robô Curador: Groq respondeu", resp.status_code, resp.text[:300])
            return None
        conteudo = resp.json()["choices"][0]["message"]["content"]
        saida = json.loads(conteudo)
        sugestoes = [s for s in saida.get("sugestoes") or [] if isinstance(s, dict) and s.get("titulo")]
        if not sugestoes:
            return None
        return {
            "resumo": str(saida.get("resumo") or "").strip(),
            "temas_ia": [t for t in saida.get("temas_ia") or [] if isinstance(t, dict) and t.get("tema")][:6],
            "ganchos_google": [g for g in saida.get("ganchos_google") or [] if isinstance(g, dict) and g.get("tendencia")][:3],
            "buscas_destaque": [str(b) for b in saida.get("buscas_destaque") or [] if b][:6],
            "sugestoes": sugestoes[:6],
            "fonte": "ia",
        }
    except Exception as e:
        print("Robô Curador: falha ao pedir sugestões à Groq:", repr(e))
        return None


def sugerir_por_regras(dados: dict) -> dict:
    """Plano B: sugestões montadas só com regras, sem IA."""
    s = []
    temas_usados = set()
    for q in dados["questoes_dificeis"]:
        if q["tema"] in temas_usados:
            continue
        temas_usados.add(q["tema"])
        quem = "Ninguém acertou" if q["acerto_pct"] == 0 else f"Só {q['acerto_pct']}% acertaram"
        s.append({
            "tipo": "mapa mental",
            "titulo": f"Revisão: {q['tema']}",
            "tema": q["tema"],
            "prioridade": "alta",
            "motivo": f"{quem} a questão “{q['pergunta'][:90]}…”.",
            "ideia": "Um mapa mental que deixe clara a ideia central dessa questão, seguido de um quiz curto de revisão.",
        })
        if len(s) == 2:
            break
    for t in dados["lacunas"]["sem_questoes_suficientes"][:2]:
        s.append({
            "tipo": "quiz",
            "titulo": f"Banco de questões: {t['tema']}",
            "tema": t["tema"],
            "prioridade": "alta" if t["disciplina"] == "historia" else "média",
            "motivo": f"O tema tem só {t['questoes']} questões e não dá para montar uma partida (mínimo 10).",
            "ideia": "Criar pelo menos 20 questões para o tema entrar nas partidas.",
        })
    for t in dados["temas_faceis"][:1]:
        s.append({
            "tipo": "quiz",
            "titulo": f"Versão desafio: {t['tema']}",
            "tema": t["tema"],
            "prioridade": "baixa",
            "motivo": f"{t['acerto_pct']}% de acerto: o quiz atual está fácil para a turma.",
            "ideia": "Questões mais interpretativas, com fontes históricas e imagens.",
        })
    if len(s) < 3 and dados["lacunas"]["historia_sem_partidas_30d"]:
        tema = dados["lacunas"]["historia_sem_partidas_30d"][0]
        s.append({
            "tipo": "vídeo curto",
            "titulo": f"Divulgar: {tema}",
            "tema": tema,
            "prioridade": "média",
            "motivo": "Ninguém jogou esse tema nos últimos 30 dias.",
            "ideia": "Um vídeo curto apresentando o tema, com link para o quiz no site.",
        })
    # Sem IA não dá pra julgar quais "em alta" têm ligação com História, então
    # o plano B usa só as sugestões de busca dos temas do site.
    buscas_destaque = []
    for t in (dados.get("tendencias") or {}).get("buscas_google", []):
        if t["tema"] != "geral" and t["buscas"]:
            buscas_destaque.append(t["buscas"][0])
    if buscas_destaque:
        s.append({
            "tipo": "resumo ativo",
            "titulo": f"Responder à busca: “{buscas_destaque[0]}”",
            "tema": buscas_destaque[0],
            "prioridade": "média",
            "origem": "google",
            "motivo": "É uma das buscas que o Google mais sugere para os temas do site.",
            "ideia": "Um resumo ou mapa mental com esse título exato, para aparecer em quem pesquisa isso.",
        })
    n = dados["numeros"]
    if n["partidas"] == 0:
        resumo = "Nenhuma partida foi registrada nesta semana, então as sugestões se apoiam nas lacunas do banco de questões."
    else:
        resumo = f"Foram {n['partidas']} partidas na semana"
        if n["acerto_medio_pct"] is not None:
            resumo += f", com acerto médio de {n['acerto_medio_pct']}%"
        resumo += "."
    return {"resumo": resumo, "temas_ia": [], "ganchos_google": [], "buscas_destaque": buscas_destaque[:6], "sugestoes": s[:6], "fonte": "regras"}


# ---------------------------------------------------------------------------
# 3. Formatação (Telegram e e-mail)
# ---------------------------------------------------------------------------
def _comparacao(atual: int, anterior: int) -> str:
    if anterior == 0:
        return ""
    diff = atual - anterior
    if diff == 0:
        return " (igual à semana passada)"
    return f" ({'+' if diff > 0 else ''}{diff} vs. semana passada)"


def texto_telegram(rel: dict) -> str:
    e = html.escape
    n = rel["numeros"]
    p = rel["periodo"]
    linhas = [
        f"🤖 <b>Robô Curador — {p['inicio']} a {p['fim']}</b>",
        "",
        f"<i>{e(rel.get('resumo') or '')}</i>",
        "",
        "📊 <b>Números da semana</b>",
        f"• Partidas: {n['partidas']}{_comparacao(n['partidas'], n['partidas_semana_anterior'])}",
    ]
    if n["respostas_de_alunos"]:
        linhas.append(f"• Respostas de alunos: {n['respostas_de_alunos']} (acerto médio {n['acerto_medio_pct']}%)")
    linhas.append(f"• Perguntas à Estudativa IA: {n['perguntas_ia']}")

    if rel.get("questoes_dificeis"):
        q = rel["questoes_dificeis"][0]
        quanto = "ninguém acertou" if q["acerto_pct"] == 0 else f"só {q['acerto_pct']}% de acerto"
        linhas += ["", f"❗ <b>Questão que mais derrubou:</b> {e(q['pergunta'][:140])}… — {quanto} ({e(q['tema'])})"]

    linhas += ["", "💡 <b>Sugestões</b>"]
    for i, s in enumerate(rel.get("sugestoes") or [], 1):
        prio = " 🔥" if str(s.get("prioridade", "")).lower() == "alta" else ""
        google = " 🔎" if str(s.get("origem", "")).lower() == "google" else ""
        linhas.append(f"{i}. {_emoji(s.get('tipo'))} <b>{e(s.get('titulo', ''))}</b>{prio}{google}")
        if s.get("motivo"):
            linhas.append(f"   ↳ {e(s['motivo'])}")

    if rel.get("ja_existiam"):
        linhas += ["", "✅ <b>Já existem no site (não sugeridas):</b> " + ", ".join(e(x) for x in rel["ja_existiam"][:6])]

    if rel.get("ganchos_google") or rel.get("buscas_destaque"):
        linhas += ["", "🔎 <b>Em alta no Google</b>"]
        for g in rel.get("ganchos_google") or []:
            linhas.append(f"• <b>{e(g.get('tendencia', ''))}</b> → {e(g.get('conexao', ''))}")
        if rel.get("buscas_destaque"):
            linhas.append("Buscas que merecem conteúdo: " + ", ".join(f"“{e(b)}”" for b in rel["buscas_destaque"][:5]))

    pend = []
    if n["mapas_pendentes"]:
        pend.append(f"{n['mapas_pendentes']} mapa(s) mental(is) para aprovar")
    if n["contribuicoes_pendentes"]:
        pend.append(f"{n['contribuicoes_pendentes']} lote(s) de perguntas de professores")
    if n["alertas_bem_estar"]:
        pend.append(f"{n['alertas_bem_estar']} alerta(s) de bem-estar na IA — veja no painel")
    if pend:
        linhas += ["", "📌 <b>Pendências</b>"] + [f"• {e(x)}" for x in pend]

    if rel.get("painel_url"):
        linhas += ["", f'🔗 <a href="{e(rel["painel_url"])}">Abrir o relatório completo no painel</a>']
    texto = "\n".join(linhas)
    return texto if len(texto) <= 4000 else texto[:3990] + "…"


def html_email(rel: dict) -> str:
    e = html.escape
    n = rel["numeros"]
    p = rel["periodo"]
    cor = "#1f6feb"

    def card(valor, rotulo):
        return (
            f'<td style="padding:12px;text-align:center;border:1px solid #e3e8ef;border-radius:10px;background:#f7f9fc">'
            f'<div style="font-size:26px;font-weight:800;color:{cor}">{e(str(valor))}</div>'
            f'<div style="font-size:12px;color:#5b6675">{e(rotulo)}</div></td>'
        )

    acerto = f"{n['acerto_medio_pct']}%" if n["acerto_medio_pct"] is not None else "—"
    cards = (
        '<table role="presentation" width="100%" cellspacing="8" style="border-collapse:separate"><tr>'
        + card(n["partidas"], "partidas")
        + card(n["respostas_de_alunos"], "respostas de alunos")
        + card(acerto, "acerto médio")
        + card(n["perguntas_ia"], "perguntas à IA")
        + "</tr></table>"
    )

    sug_html = ""
    for i, s in enumerate(rel.get("sugestoes") or [], 1):
        prio = str(s.get("prioridade", "")).lower()
        cor_prio = {"alta": "#d93025", "média": "#e37400", "media": "#e37400"}.get(prio, "#5b6675")
        sug_html += (
            '<div style="border:1px solid #e3e8ef;border-radius:12px;padding:14px 16px;margin:10px 0">'
            f'<div style="font-size:16px;font-weight:700">{i}. {_emoji(s.get("tipo"))} {e(s.get("titulo", ""))}</div>'
            f'<div style="font-size:12px;color:#5b6675;margin:4px 0 8px">{e(s.get("tipo", ""))} · {e(s.get("tema", ""))} · '
            f'<b style="color:{cor_prio}">prioridade {e(prio or "—")}</b>'
            + (" · 🔎 tendência do Google" if str(s.get("origem", "")).lower() == "google" else "")
            + "</div>"
            f'<div style="font-size:14px"><b>Por quê:</b> {e(s.get("motivo", ""))}</div>'
            f'<div style="font-size:14px;margin-top:4px"><b>Ideia:</b> {e(s.get("ideia", ""))}</div>'
            "</div>"
        )

    dif_html = ""
    if rel.get("questoes_dificeis"):
        linhas = "".join(
            f'<tr><td style="padding:6px 8px;border-bottom:1px solid #eef1f5">{e(q["pergunta"][:160])}'
            f'<div style="color:#5b6675;font-size:12px">{e(q["tema"])} · resposta: {e(q["resposta_correta"][:80])}</div></td>'
            f'<td style="padding:6px 8px;border-bottom:1px solid #eef1f5;text-align:right;white-space:nowrap;color:#d93025;font-weight:700">'
            f'{q["acerto_pct"]}%</td></tr>'
            for q in rel["questoes_dificeis"][:6]
        )
        dif_html = (
            '<h3 style="margin:24px 0 6px">❗ Questões com mais erros</h3>'
            f'<table width="100%" style="border-collapse:collapse;font-size:14px">{linhas}</table>'
        )

    ia_html = ""
    if rel.get("temas_ia"):
        itens = "".join(f"<li>{e(t['tema'])} ({e(str(t.get('vezes', '')))}x)</li>" for t in rel["temas_ia"])
        ia_html = f'<h3 style="margin:24px 0 6px">🤖 O que os alunos perguntaram à IA</h3><ul style="font-size:14px">{itens}</ul>'

    google_html = ""
    if rel.get("ganchos_google") or rel.get("buscas_destaque"):
        ganchos = "".join(
            f"<li><b>{e(g.get('tendencia', ''))}</b> → {e(g.get('conexao', ''))}</li>"
            for g in rel.get("ganchos_google") or []
        )
        buscas = "".join(
            f'<span style="display:inline-block;background:#eef4ff;border-radius:999px;padding:4px 10px;margin:3px 4px 3px 0;font-size:13px">{e(b)}</span>'
            for b in rel.get("buscas_destaque") or []
        )
        google_html = (
            '<h3 style="margin:24px 0 6px">🔎 Em alta no Google</h3>'
            + (f'<ul style="font-size:14px">{ganchos}</ul>' if ganchos else "")
            + (f'<div style="font-size:13px;color:#5b6675;margin:6px 0 4px">Buscas que merecem um conteúdo no site:</div><div>{buscas}</div>' if buscas else "")
        )

    jog_html = ""
    if rel.get("temas_mais_jogados"):
        itens = "".join(f"<li>{e(t)} — {c} partida(s)</li>" for t, c in rel["temas_mais_jogados"][:6])
        jog_html = f'<h3 style="margin:24px 0 6px">🎮 Temas mais jogados</h3><ul style="font-size:14px">{itens}</ul>'

    pend = []
    if n["mapas_pendentes"]:
        pend.append(f"{n['mapas_pendentes']} mapa(s) mental(is) para aprovar")
    if n["contribuicoes_pendentes"]:
        pend.append(f"{n['contribuicoes_pendentes']} lote(s) de perguntas de professores para revisar")
    if n["alertas_bem_estar"]:
        pend.append(f"{n['alertas_bem_estar']} alerta(s) de bem-estar nas perguntas à IA (veja no painel)")
    pend_html = ""
    if pend:
        pend_html = '<h3 style="margin:24px 0 6px">📌 Pendências</h3><ul style="font-size:14px">' + "".join(f"<li>{e(x)}</li>" for x in pend) + "</ul>"

    botao = ""
    if rel.get("painel_url"):
        botao = (
            f'<p style="margin:28px 0 8px"><a href="{e(rel["painel_url"])}" '
            f'style="background:{cor};color:#fff;text-decoration:none;padding:12px 20px;border-radius:10px;font-weight:700">'
            "Abrir no painel</a></p>"
        )

    fonte = "Sugestões geradas pela Estudativa IA." if rel.get("fonte") == "ia" else "Sugestões geradas por regras automáticas (a IA não respondeu desta vez)."

    return (
        '<div style="font-family:Arial,Helvetica,sans-serif;max-width:640px;margin:0 auto;color:#1c2430;line-height:1.45">'
        f'<h2 style="margin:0 0 4px">🤖 Robô Curador do Estudativa</h2>'
        f'<div style="color:#5b6675;font-size:13px;margin-bottom:14px">Semana de {p["inicio"]} a {p["fim"]}</div>'
        f'<p style="font-size:15px">{e(rel.get("resumo") or "")}</p>'
        f"{cards}"
        '<h3 style="margin:24px 0 6px">💡 Sugestões de conteúdo</h3>'
        f"{sug_html}{google_html}{dif_html}{ia_html}{jog_html}{pend_html}{botao}"
        f'<p style="color:#8a94a3;font-size:12px;margin-top:28px">{fonte} O robô só sugere — nada foi publicado no site.</p>'
        "</div>"
    )


# ---------------------------------------------------------------------------
# 4. Envio
# ---------------------------------------------------------------------------
async def enviar_telegram(texto: str) -> dict:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        return {"ok": False, "erro": "Telegram não configurado (faltam TELEGRAM_BOT_TOKEN e/ou TELEGRAM_CHAT_ID)."}
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={"chat_id": chat_id, "text": texto, "parse_mode": "HTML", "disable_web_page_preview": True},
            )
        if r.status_code == 200 and r.json().get("ok"):
            return {"ok": True}
        return {"ok": False, "erro": f"Telegram respondeu {r.status_code}: {r.text[:200]}"}
    except Exception as e:
        return {"ok": False, "erro": f"Falha ao falar com o Telegram: {e!r}"}


async def enviar_email(assunto: str, corpo_html: str, corpo_texto: str) -> dict:
    chave = os.environ.get("RESEND_API_KEY", "").strip()
    para = [x.strip() for x in os.environ.get("CURADOR_EMAIL_PARA", "").split(",") if x.strip()]
    remetente = os.environ.get("CURADOR_EMAIL_DE", "").strip() or "Robô Curador Estudativa <onboarding@resend.dev>"
    if not chave or not para:
        return {"ok": False, "erro": "E-mail não configurado (faltam RESEND_API_KEY e/ou CURADOR_EMAIL_PARA)."}
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.post(
                "https://api.resend.com/emails",
                headers={"Authorization": f"Bearer {chave}"},
                json={"from": remetente, "to": para, "subject": assunto, "html": corpo_html, "text": corpo_texto},
            )
        if r.status_code in (200, 201):
            return {"ok": True}
        return {"ok": False, "erro": f"Resend respondeu {r.status_code}: {r.text[:200]}"}
    except Exception as e:
        return {"ok": False, "erro": f"Falha ao falar com o Resend: {e!r}"}


async def descobrir_chats_telegram() -> dict:
    """Ajuda na configuração: lista os chats que mandaram mensagem ao bot."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        return {"ok": False, "erro": "Configure primeiro TELEGRAM_BOT_TOKEN no Render."}
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.get(f"https://api.telegram.org/bot{token}/getUpdates")
        dados = r.json()
        if not dados.get("ok"):
            return {"ok": False, "erro": f"Telegram recusou: {str(dados)[:200]}"}
        chats = {}
        for u in dados.get("result", []):
            msg = u.get("message") or u.get("edited_message") or {}
            chat = msg.get("chat") or {}
            if chat.get("id"):
                nome = chat.get("first_name") or chat.get("title") or chat.get("username") or ""
                chats[str(chat["id"])] = nome
        return {"ok": True, "chats": [{"chat_id": k, "nome": v} for k, v in chats.items()]}
    except Exception as e:
        return {"ok": False, "erro": f"Falha ao falar com o Telegram: {e!r}"}


# ---------------------------------------------------------------------------
# 5. Tudo junto
# ---------------------------------------------------------------------------
async def gerar_relatorio(*, load_records, topics, groq_key, groq_model, painel_url="", dias=7) -> dict:
    dados = coletar_dados(load_records, topics, dias)
    try:
        dados["tendencias"] = await buscar_tendencias(topics)
    except Exception as e:
        dados["tendencias"] = {"em_alta_brasil": [], "buscas_google": [], "erros": [f"Tendências: {e!r}"[:160]]}
    # A IA recebe os dados sem a lista completa de perguntas de alunos repetida
    # no relatório salvo — ela só volta agrupada por assunto (temas_ia).
    dados["catalogo"] = await carregar_catalogo()
    _lacunas_pelo_site(dados)
    sugestoes = _sem_repetidos(await sugerir_com_ia(dados, groq_key, groq_model), dados["catalogo"])
    if not sugestoes or not sugestoes.get("sugestoes"):
        sugestoes = _sem_repetidos(sugerir_por_regras(dados), dados["catalogo"])
    rel = {k: v for k, v in dados.items() if k not in ("perguntas_ia", "catalogo")}
    rel.update(sugestoes)
    rel["painel_url"] = painel_url
    return rel


async def enviar_relatorio(rel: dict, telegram=True, email=True) -> dict:
    envio = {}
    if telegram:
        envio["telegram"] = await enviar_telegram(texto_telegram(rel))
    if email:
        assunto = f"🤖 Robô Curador — sugestões da semana ({rel['periodo']['inicio']} a {rel['periodo']['fim']})"
        texto_simples = re.sub(r"<[^>]+>", "", texto_telegram(rel))
        envio["email"] = await enviar_email(assunto, html_email(rel), html.unescape(texto_simples))
    return envio
