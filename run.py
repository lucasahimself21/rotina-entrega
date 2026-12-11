#!/usr/bin/env python3
"""Executor em nuvem (GitHub Actions) da rotina de entregáveis PagarFy + Hotmart."""
import glob, json, os, re, subprocess, sys, time, urllib.request, urllib.error
from datetime import datetime, timezone, timedelta

SKILLS = os.path.expanduser("~/.claude/skills")
SITES = os.path.expanduser("~/Documents/sites")
PAGARFY = f"{SKILLS}/tools:pagarfy/pagarfy.js"
EBOOKS_LOTE = f"{SKILLS}/tools:lovable/ebooks-lote.py"
EBOOK_DIRETO = f"{SKILLS}/tools:lovable/ebook-direto.py"
SUBIR_R2 = f"{SKILLS}/tools:r2/subir.sh"
ACESSO_MJS = f"{SKILLS}/tools:r2/acesso.mjs"
LEITOR_MJS = f"{SKILLS}/tools:r2/leitor.mjs"
TRAVA_SH = f"{SKILLS}/tools:nuvem/nuvem-trava.sh"
LOG_SH = f"{SKILLS}/tools:nuvem/nuvem-log.sh"
GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
R2_BASE_URL = os.environ.get("R2_BASE_URL", "").strip().rstrip("/")

MSG_PADRAO = (
    "Seu material está pronto! Acesse o link abaixo usando o mesmo e-mail da compra "
    "para visualizar e baixar seus arquivos:"
)

def brt_now():
    return (datetime.now(timezone.utc) - timedelta(hours=3)).strftime("%d/%m/%Y %H:%M")

def log_nuvem(msg, public_msg=None):
    line = f"{brt_now()} · [GHA] {msg}"
    pub = f"{brt_now()} · [GHA] {public_msg if public_msg is not None else msg}"
    print(pub, flush=True)
    if os.path.exists(LOG_SH):
        subprocess.run(["bash", LOG_SH, line], capture_output=True, text=True, check=False)

def run_json(cmd, timeout=120):
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    out = (r.stdout or "") + "\n" + (r.stderr or "")
    try:
        return json.loads(out[out.index("{"):out.rindex("}") + 1])
    except Exception:
        return {"ok": False, "raw": out[-800:], "rc": r.returncode}

def trava(acao, chave):
    r = subprocess.run(["bash", TRAVA_SH, acao, chave], capture_output=True, text=True)
    return r.returncode == 0

def _listar_modelos_gemini():
    url = f"https://generativelanguage.googleapis.com/v1beta/models?key={GEMINI_KEY}"
    try:
        with urllib.request.urlopen(url, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        nomes = [
            m["name"].removeprefix("models/")
            for m in data.get("models", [])
            if "generateContent" in (m.get("supportedGenerationMethods") or [])
        ]
        # Prioriza modelos flash mais leves/estáveis, depois pro
        return sorted(
            nomes,
            key=lambda n: (
                0 if "flash" in n and "tts" not in n and "image" not in n else 1,
                0 if "lite" in n else 1,
                n,
            ),
        )
    except Exception as e:
        print(f"Aviso: falha ao listar modelos Gemini: {e}", flush=True)
        return []

def gemini_json(prompt):
    if not GEMINI_KEY:
        raise RuntimeError("GEMINI_API_KEY ausente")
    body = json.dumps({
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0.4}
    }).encode("utf-8")

    def tentar_modelo(model):
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={GEMINI_KEY}"
        req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
        last_err = None
        for attempt in range(3):
            try:
                with urllib.request.urlopen(req, timeout=90) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                txt = data["candidates"][0]["content"]["parts"][0]["text"]
                return json.loads(txt), None
            except urllib.error.HTTPError as e:
                print(f"gemini {model} tentativa {attempt + 1}/3: HTTP {e.code}", flush=True)
                last_err = e
                if e.code in (400, 404):
                    break
                if attempt < 2:
                    time.sleep(3 * (attempt + 1))
            except Exception as e:
                print(f"gemini {model} tentativa {attempt + 1}/3: {e}", flush=True)
                last_err = e
                if attempt < 2:
                    time.sleep(3 * (attempt + 1))
        return None, last_err

    res, last_err = tentar_modelo(GEMINI_MODEL)
    if res is not None:
        return res

    for model in _listar_modelos_gemini():
        if model == GEMINI_MODEL:
            continue
        res, err = tentar_modelo(model)
        if res is not None:
            return res
        last_err = err
    raise last_err

def strip_html(html):
    html = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html, flags=re.S | re.I)
    txt = re.sub(r"<[^>]+>", " ", html)
    return re.sub(r"\s+", " ", txt).strip()

def find_site_for_product(prod_id, prod_name):
    # Busca por nome e procura product_id correspondente
    term = re.sub(r"[^a-zA-Z0-9À-ÿ ]", " ", prod_name).strip()[:40]
    res = run_json(["node", PAGARFY, "sites", "--busca", term, "--html"])
    sites = res.get("sites") or []
    match = next((s for s in sites if s.get("product_id") == prod_id), None)
    if not match and sites:
        match = sites[0]
    if not match:
        # fallback: listar ultimos sites sem busca
        res2 = run_json(["node", PAGARFY, "sites", "--html"])
        sites2 = res2.get("sites") or []
        match = next((s for s in sites2 if s.get("product_id") == prod_id), None)
    return match

def safe_filename(name):
    return re.sub(r'[:/\\*?"<>|]', "-", name).strip()

def r2_list(oft):
    r2_env = {}
    env_p = f"{SKILLS}/tools:r2/.env"
    if os.path.exists(env_p):
        for l in open(env_p):
            if "=" in l and not l.startswith("#"):
                k, v = l.strip().split("=", 1)
                r2_env[k] = v
    chave = r2_env.get("R2_CHAVE", "")
    if not R2_BASE_URL:
        return ""
    url = f"{R2_BASE_URL}/{oft}/"
    req = urllib.request.Request(url, headers={"x-chave": chave})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.read().decode("utf-8", "replace")
    except Exception:
        return ""

def processar_produto(prod_id, prod_name, precisa_principal, bumps_pendentes):
    chave = f"p-{prod_id}"
    if not trava("pegar", chave):
        print("Pulado item: travado por outra execução", flush=True)
        return

    try:
        prod_info = run_json(["node", PAGARFY, "produto", prod_id])
        prod_obj = prod_info.get("produto") or prod_info
        all_bumps = prod_obj.get("order_bumps") or []

        site = find_site_for_product(prod_id, prod_name)
        if not site:
            log_nuvem(f"ERRO {prod_name} ({prod_id}): site não encontrado no PagarFy", "ERRO: site não encontrado")
            return

        slug = site.get("slug") or ""
        m = re.search(r"oft\d+[a-z]*", slug, re.I)
        oft = m.group(0).lower() if m else slug
        site_name = site.get("site_name") or f"{oft}-produto"
        pasta = os.path.join(SITES, site_name)
        os.makedirs(f"{pasta}/entregaveis", exist_ok=True)
        html_content = site.get("html_content") or ""
        if html_content:
            open(f"{pasta}/index.html", "w", encoding="utf-8").write(html_content)

        site_text = strip_html(html_content)[:9000]
        # Se "Leve todos" está pendente, precisa gerar todos os bumps que não têm link ainda
        tem_combo = any("leve todos" in (b.get("label") or "").lower() for b in bumps_pendentes)
        bumps_alvo = []
        if tem_combo:
            for b in all_bumps:
                lbl = b.get("label") or ""
                if "leve todos" in lbl.lower():
                    continue
                if not re.search(r"https?://", str(b.get("delivery_content") or "")):
                    bumps_alvo.append(b)
        else:
            for b in bumps_pendentes:
                if "leve todos" not in (b.get("label") or "").lower():
                    bumps_alvo.append(b)

        # Deduplicar por id
        seen_b = set()
        bumps_unicos = []
        for b in bumps_alvo:
            bid = b.get("id") or b.get("orderbump")
            if bid and bid not in seen_b:
                seen_b.add(bid)
                bumps_unicos.append(b)

        # Montar pedido pro Gemini planejar os PDFs necessários
        pedidos_desc = []
        if precisa_principal:
            pedidos_desc.append(f"- PRINCIPAL: '{safe_filename(prod_name)}' (entre 30 e 100 páginas, 2-4 itens por página conforme promessa do site)")
            pedidos_desc.append("- BÔNUS DO SITE: extrair os bônus prometidos na página (Bônus 1, Bônus 2; se Bônus 3 for APP, gerar app_html; senão gerar PDF Bônus 3) — até 25 páginas cada")
            pedidos_desc.append("- BÔNUS EXTRAS: criar 3 bônus extras curtos e úteis pro mesmo público (Bônus Extra 1, 2, 3), 8 a 12 páginas cada")
        for b in bumps_unicos:
            lbl = safe_filename(b.get("label") or b.get("name") or "")
            pedidos_desc.append(f"- ORDERBUMP (nome exato do arquivo): '{lbl}.pdf' (10 a 20 páginas, 2-4 itens práticos por página)")

        if not pedidos_desc and not tem_combo:
            return

        prompt = f"""Você é um especialista em criação de infoprodutos práticos (e-books visuais em PDF) no Brasil.
Produto: {prod_name}
Oferta: {oft}
Texto da página de vendas:
\"\"\"{site_text}\"\"\"

Itens para planejar agora:
{chr(10).join(pedidos_desc)}

Regras obrigatórias:
1. Cada PDF tem 'nome_arquivo' (sem barras, ex: '{safe_filename(prod_name)}.pdf' ou 'Bônus 1 - Nome.pdf' ou '<Label do Bump>.pdf'), 'prefixo' (curto sem espaços, ex: 'principal', 'bonus1', 'bump1'), 'cabecalho' (texto com Título, Subtítulo, Público, Idioma: Português do Brasil, e Guia Visual com cores hex profissionais e estilo realista sem imagens fictícias) e 'titulos' (lista de strings no formato '1. Capa: ...', '2. Sumário', '3. ... (descrição rica do que vai na página: colunas, passos, exemplo)', ..., última página 'N. Encerramento e Próximos Passos').
2. Nunca deixe títulos repetidos. Cada página de conteúdo tem 2 a 4 itens reais com detalhes entre parênteses.
3. Para PRINCIPAL: respeite a quantidade prometida no site (2 a 4 itens por página, máximo 100 páginas). Para BÔNUS e ORDERBUMP: máximo 25 páginas (10 a 20 páginas).
4. Se houver um Bônus 3 que seja APP/Calculadora/Controle interativo, retorne também 'app_html': {{"nome_arquivo": "Bônus 3 - <Nome do App>.html", "html": "<!DOCTYPE html>..."}} com um app HTML mobile completo em arquivo único usando localStorage (e não inclua esse app na lista 'pdfs'). Caso contrário, 'app_html': null.

Retorne JSON estrito no formato:
{{
  "pdfs": [
    {{
      "prefixo": "string",
      "nome_arquivo": "string.pdf",
      "cabecalho": "string",
      "titulos": ["1. ...", "2. ..."]
    }}
  ],
  "app_html": null
}}"""

        plano = gemini_json(prompt)
        pdfs = plano.get("pdfs") or []
        app_html = plano.get("app_html")

        lote = []
        arquivos_finais = []
        r2_atual = r2_list(oft)

        for item in pdfs:
            nome_arq = safe_filename(item["nome_arquivo"])
            if not nome_arq.lower().endswith(".pdf"):
                nome_arq += ".pdf"
            pdf_path = f"{pasta}/entregaveis/{nome_arq}"
            if nome_arq in r2_atual or os.path.exists(pdf_path):
                if os.path.exists(pdf_path):
                    arquivos_finais.append(pdf_path)
                continue
            eb_dir = f"{pasta}/ebook-{item['prefixo']}"
            os.makedirs(eb_dir, exist_ok=True)
            tit_path = f"{eb_dir}/titulos.txt"
            cab_path = f"{eb_dir}/cabecalho.txt"
            open(tit_path, "w", encoding="utf-8").write("\n".join(item["titulos"]) + "\n")
            open(cab_path, "w", encoding="utf-8").write(item["cabecalho"] + "\n")
            lote.append({
                "out": eb_dir,
                "pdf": pdf_path,
                "titulos": tit_path,
                "cabecalho": cab_path,
                "tarefa": f"{oft} {item['prefixo']}"
            })
            arquivos_finais.append(pdf_path)

        if app_html and app_html.get("html") and app_html.get("nome_arquivo"):
            app_nome = safe_filename(app_html["nome_arquivo"])
            if not app_nome.lower().endswith(".html"):
                app_nome += ".html"
            app_path = f"{pasta}/entregaveis/{app_nome}"
            open(app_path, "w", encoding="utf-8").write(app_html["html"])
            arquivos_finais.append(app_path)

        if lote:
            lote_path = f"{pasta}/lote-nuvem.json"
            json.dump(lote, open(lote_path, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
            print(f"Gerando {len(lote)} PDF(s)...", flush=True)
            r = subprocess.run(["python3", EBOOKS_LOTE, lote_path], capture_output=True, text=True, timeout=3600)
            prontos = sum(1 for item in lote if os.path.exists(item["pdf"]))
            print(f"Lote PDF concluído: {prontos}/{len(lote)} (rc={r.returncode})", flush=True)

            # Retry individual para qualquer PDF que não saiu
            for item in lote:
                if not os.path.exists(item["pdf"]):
                    print("Retentando PDF pendente...", flush=True)
                    subprocess.run([
                        "python3", EBOOK_DIRETO,
                        "--out", item["out"], "--pdf", item["pdf"],
                        "--titulos", item["titulos"], "--cabecalho", item["cabecalho"],
                        "--tarefa", item["tarefa"]
                    ], capture_output=True, text=True, check=False, timeout=1800)

        arquivos_existentes = [a for a in arquivos_finais if os.path.exists(a)]
        if not arquivos_existentes:
            log_nuvem(f"ERRO {oft} ({prod_id}): nenhum arquivo gerado", "ERRO: nenhum arquivo gerado")
            return

        # Subir pro R2
        r_up = subprocess.run(["bash", SUBIR_R2, oft, *arquivos_existentes], capture_output=True, text=True)
        print(f"Upload R2: rc={r_up.returncode} ({len(arquivos_existentes)} arquivo(s))", flush=True)
        if not R2_BASE_URL:
            raise RuntimeError("R2_BASE_URL ausente")
        link_pasta = f"{R2_BASE_URL}/{oft}/"

        # Configurar entrega no PagarFy
        if precisa_principal:
            run_json(["node", PAGARFY, "entrega", prod_id, "--links", link_pasta, "--msg", MSG_PADRAO, "--modo", "links"])

        for b in bumps_pendentes:
            bid = b.get("orderbump") or b.get("id")
            if bid:
                run_json(["node", PAGARFY, "entrega-orderbump", prod_id, bid, "--texto", link_pasta])

        # Área de membros + leitor
        r_ac = subprocess.run(["node", ACESSO_MJS, oft, "--aplicar"], capture_output=True, text=True, check=False)
        r_le = subprocess.run(["node", LEITOR_MJS, oft], capture_output=True, text=True, check=False)
        if r_ac.returncode != 0 or r_le.returncode != 0:
            print(f"Área/leitor: acesso_rc={r_ac.returncode} leitor_rc={r_le.returncode}", flush=True)

        # Reenviar e-mails pelo próprio gateway
        r_reenv = run_json(["node", PAGARFY, "reenviar", prod_id])
        print(f"reenviar: ok={r_reenv.get('ok')} count={r_reenv.get('count', 0)}", flush=True)
        time.sleep(90)
        vendas_paid = run_json(["node", PAGARFY, "vendas", "--produto", prod_id, "--status", "paid"])
        txs = vendas_paid.get("transactions") or vendas_paid.get("vendas") or []
        pendentes_email = [v.get("id") for v in txs if v.get("email_status") != "sent"]
        if pendentes_email:
            r_reenv2 = run_json(["node", PAGARFY, "reenviar", prod_id, "--vendas", ",".join(pendentes_email)])
            print(f"reenviar pendentes: ok={r_reenv2.get('ok')} count={r_reenv2.get('count', 0)}", flush=True)

        log_nuvem(
            f"ENTREGUE {oft} ({prod_id}): {len(arquivos_existentes)} arquivo(s), link {link_pasta}",
            f"ENTREGUE: {len(arquivos_existentes)} arquivo(s)",
        )
    finally:
        trava("soltar", chave)

def main():
    if not (os.path.exists(EBOOKS_LOTE) and os.path.exists(EBOOK_DIRETO)):
        log_nuvem("AMBIENTE DA NUVEM DESATUALIZADO: falta ebooks-lote.py")
        sys.exit(1)

    pend = run_json(["node", PAGARFY, "pendencias"])
    if not pend.get("ok"):
        log_nuvem(f"ERRO pendencias PagarFy: {pend}", f"ERRO pendencias: rc={pend.get('rc', 'erro')}")
        sys.exit(1)

    por_produto = {}
    for p in (pend.get("criar_produto") or []):
        pid = p.get("produto_id") or p.get("id")
        if pid:
            por_produto.setdefault(pid, {"nome": p.get("produto") or p.get("name"), "principal": False, "bumps": []})["principal"] = True

    for b in (pend.get("criar_produto_orderbump") or []):
        pid = b.get("produto_id")
        if pid:
            por_produto.setdefault(pid, {"nome": b.get("produto"), "principal": False, "bumps": []})["bumps"].append(b)

    if not por_produto:
        log_nuvem("ambiente ok · nada a fazer")
        return

    print(f"Produtos pendentes: {len(por_produto)}", flush=True)
    for pid, info in por_produto.items():
        processar_produto(pid, info["nome"], info["principal"], info["bumps"])

    log_nuvem(f"ambiente ok · rodada concluída ({len(por_produto)} produto(s))")

if __name__ == "__main__":
    main()
