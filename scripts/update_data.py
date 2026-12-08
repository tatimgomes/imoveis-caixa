#!/usr/bin/env python3
"""
Baixa a lista de imóveis da Caixa diretamente do site oficial usando Playwright
(simula browser real, contornando o bloqueio 403 para datacenters) e gera o
arquivo data.json consumido pelo painel (index.html).

Uso:
    python scripts/update_data.py
"""

import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

CAIXA_DOWNLOAD_PAGE = "https://venda-imoveis.caixa.gov.br/sistema/download-lista.asp"
CAIXA_CSV_BASE      = "https://venda-imoveis.caixa.gov.br/listaweb"

UFS = [
    "AC","AL","AM","AP","BA","CE","DF","ES","GO","MA","MG","MS","MT",
    "PA","PB","PE","PI","PR","RJ","RN","RO","RR","RS","SC","SE","SP","TO"
]

OUTPUT_PATH = "data.json"
DATA_DIR    = "data"


# ── helpers de parsing ────────────────────────────────────────────────────────

def decode_csv(raw: bytes) -> str:
    for enc in ("windows-1252", "latin1", "utf-8"):
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            pass
    return raw.decode("utf-8", errors="replace")


def parse_br_number(s: str):
    if s is None:
        return None
    s = s.strip()
    if s in ("", "-"):
        return None
    s = s.replace(".", "").replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def parse_descricao(desc: str):
    out = {"tipo": "", "area": None, "area_priv": None, "quartos": None, "vagas": None}
    if not desc:
        return out
    out["tipo"] = desc.split(",")[0].strip()

    m = re.search(r"([\d]+\.[\d]+|\d+)\s*de\s*área\s*total", desc, re.I)
    if m:
        out["area"] = float(m.group(1))

    m = re.search(r"([\d]+\.[\d]+|\d+)\s*de\s*área\s*privativa", desc, re.I)
    if m:
        out["area_priv"] = float(m.group(1))

    m = re.search(r"(\d+)\s*qto", desc, re.I)
    if m:
        out["quartos"] = int(m.group(1))

    m = re.search(r"(\d+)\s*vaga", desc, re.I)
    if m:
        out["vagas"] = int(m.group(1))

    return out


def parse_csv(text: str):
    lines = [l for l in re.split(r"\r\n|\r|\n", text) if l.strip()]
    if len(lines) < 2:
        raise ValueError("CSV vazio ou formato inesperado.")

    # data de geração declarada pela Caixa (linha 0)
    gen_date = None
    m = re.search(r"(\d{2}/\d{2}/\d{4})", lines[0])
    if m:
        gen_date = m.group(1)

    # localiza linha de cabeçalho
    header_idx = None
    for i in range(min(len(lines), 5)):
        if re.search(r"UF;\s*Cidade|N[°ºo]\s*do\s*im[oó]vel", lines[i], re.I):
            header_idx = i
            break
    if header_idx is None:
        header_idx = 1

    headers = [h.strip().lower() for h in lines[header_idx].split(";")]

    def col_index(*names):
        for name in names:
            for i, h in enumerate(headers):
                if name in h:
                    return i
        return -1

    idx = {
        "cod":         col_index("imóvel", "imovel"),
        "uf":          col_index("uf"),
        "cidade":      col_index("cidade"),
        "bairro":      col_index("bairro"),
        "endereco":    col_index("endereço", "endereco"),
        "preco":       col_index("preço", "preco"),
        "avaliacao":   col_index("avaliação", "avaliacao"),
        "desconto":    col_index("desconto"),
        "financiamento": col_index("financiamento"),
        "descricao":   col_index("descrição", "descricao"),
        "modalidade":  col_index("modalidade"),
        "link":        col_index("link"),
    }

    if idx["cod"] == -1 or idx["preco"] == -1 or idx["cidade"] == -1:
        raise ValueError("Colunas esperadas não encontradas no CSV.")

    rows = []
    for line in lines[header_idx + 1:]:
        cols = line.split(";")
        if len(cols) < 3:
            continue
        cod_raw = cols[idx["cod"]].strip()
        if not cod_raw or not re.search(r"\d", cod_raw):
            continue

        desc   = cols[idx["descricao"]].strip() if idx["descricao"] != -1 else ""
        parsed = parse_descricao(desc)

        desconto = None
        if idx["desconto"] != -1:
            draw = cols[idx["desconto"]].strip()
            if draw:
                try:
                    desconto = float(draw.replace(",", ".")) / 100
                except ValueError:
                    pass

        rows.append({
            "cod":         re.sub(r"\D", "", cod_raw),
            "uf":          cols[idx["uf"]].strip()          if idx["uf"]          != -1 else "",
            "cidade":      cols[idx["cidade"]].strip(),
            "bairro":      cols[idx["bairro"]].strip()      if idx["bairro"]      != -1 else "",
            "endereco":    cols[idx["endereco"]].strip()    if idx["endereco"]    != -1 else "",
            "tipo":        parsed["tipo"],
            "area":        parsed["area"],
            "area_priv":   parsed["area_priv"],
            "quartos":     parsed["quartos"],
            "vagas":       parsed["vagas"],
            "preco":       parse_br_number(cols[idx["preco"]]),
            "avaliacao":   parse_br_number(cols[idx["avaliacao"]]) if idx["avaliacao"] != -1 else None,
            "desconto":    desconto,
            "financiamento": cols[idx["financiamento"]].strip() if idx["financiamento"] != -1 else "",
            "modalidade":  cols[idx["modalidade"]].strip()  if idx["modalidade"]  != -1 else "",
            "link":        cols[idx["link"]].strip()        if idx["link"]        != -1 else "",
        })

    return rows, gen_date


# ── download via Playwright ───────────────────────────────────────────────────

def fetch_all_csvs_playwright() -> dict[str, bytes]:
    """
    Abre o site da Caixa com Playwright (browser real), intercepta as respostas
    dos CSVs e retorna {uf: bytes_do_csv}.
    """
    results = {}

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
            accept_downloads=True,
            locale="pt-BR",
        )

        # visita a página de download uma vez para pegar cookies de sessão
        page = context.new_page()
        print("  Abrindo página de download da Caixa ...", file=sys.stderr)
        try:
            page.goto(CAIXA_DOWNLOAD_PAGE, timeout=30_000, wait_until="domcontentloaded")
        except PWTimeout:
            print("  Timeout na página de download — continuando mesmo assim.", file=sys.stderr)

        for uf in UFS:
            csv_url = f"{CAIXA_CSV_BASE}/Lista_imoveis_{uf}.csv"
            print(f"  [{uf}] baixando ...", file=sys.stderr, end=" ", flush=True)
            try:
                resp = context.request.get(
                    csv_url,
                    headers={
                        "Referer": CAIXA_DOWNLOAD_PAGE,
                        "Accept": "text/csv,text/plain,*/*",
                    },
                    timeout=60_000,
                )
                if resp.status == 200:
                    body = resp.body()
                    # sanidade: deve conter ao menos uma linha de dados
                    snippet = body[:200]
                    if b"Caixa" in snippet or b"imovel" in snippet.lower() or b";" in snippet:
                        results[uf] = body
                        print(f"OK ({len(body)//1024}KB)", file=sys.stderr)
                    else:
                        print(f"resposta suspeita (não parece CSV) — pulando.", file=sys.stderr)
                else:
                    print(f"HTTP {resp.status} — pulando.", file=sys.stderr)
            except Exception as e:
                print(f"erro: {e} — pulando.", file=sys.stderr)

        browser.close()

    return results


# ── main ──────────────────────────────────────────────────────────────────────

def main():
    print("Iniciando download dos CSVs via Playwright ...", file=sys.stderr)

    os.makedirs(DATA_DIR, exist_ok=True)

    csv_map = fetch_all_csvs_playwright()

    if not csv_map:
        raise SystemExit("Nenhum CSV baixado — abortando para não sobrescrever a base atual.")

    all_rows  = []
    ufs_meta  = []
    gen_date  = None

    for uf in UFS:
        raw = csv_map.get(uf)
        if not raw:
            continue

        text = decode_csv(raw)

        try:
            rows, gd = parse_csv(text)
        except Exception as e:
            print(f"  [{uf}] erro ao processar CSV: {e}", file=sys.stderr)
            continue

        if not rows:
            print(f"  [{uf}] nenhum imóvel — pulando.", file=sys.stderr)
            continue

        if gen_date is None and gd:
            gen_date = gd

        fname = f"{uf}.json"
        with open(os.path.join(DATA_DIR, fname), "w", encoding="utf-8") as f:
            json.dump(rows, f, ensure_ascii=False, separators=(",", ":"))

        ufs_meta.append({"uf": uf, "count": len(rows), "file": f"{DATA_DIR}/{fname}"})
        all_rows.extend(rows)
        print(f"  [{uf}] {len(rows)} imóveis salvos.", file=sys.stderr)

    if not all_rows:
        raise SystemExit("Nenhum imóvel processado — abortando.")

    index = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source_date":  gen_date,   # data declarada pela Caixa no cabeçalho do CSV
        "total_count":  len(all_rows),
        "ufs":          ufs_meta,
    }

    with open(OUTPUT_PATH, "w", encoding="utf-8") as f:
        json.dump(index, f, ensure_ascii=False, separators=(",", ":"))

    print(
        f"\nOK: {len(all_rows)} imóveis em {len(ufs_meta)} UFs "
        f"(pasta {DATA_DIR}/) + índice {OUTPUT_PATH} "
        f"(data de geração da fonte: {gen_date})",
        file=sys.stderr,
    )


if __name__ == "__main__":
    main()
