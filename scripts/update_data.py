#!/usr/bin/env python3
"""
Baixa a lista de imóveis da Caixa por estado (via mirror do GitHub, que contorna
o bloqueio 403 do site da Caixa para datacenters) e gera o arquivo data.json
consumido pelo painel (index.html).

Mirror usado: https://github.com/vinirib/caixa-csv-mirror
Os CSVs por UF são atualizados a cada 6h no mirror.

Uso:
    python scripts/update_data.py
"""

import json
import os
import re
import sys
import urllib.request
from datetime import datetime, timezone

# Mirror do GitHub — contorna o bloqueio 403 do site da Caixa para datacenters
MIRROR_BASE = "https://github.com/vinirib/caixa-csv-mirror/releases/download/latest"
# Fallback direto da Caixa (usado apenas se o mirror falhar para uma UF)
CAIXA_BASE = "https://venda-imoveis.caixa.gov.br/listaweb"

UFS = [
    "AC","AL","AM","AP","BA","CE","DF","ES","GO","MA","MG","MS","MT",
    "PA","PB","PE","PI","PR","RJ","RN","RO","RR","RS","SC","SE","SP","TO"
]

OUTPUT_PATH = "data.json"
DATA_DIR = "data"


def fetch_csv_text(url: str, label: str = "") -> str:
    """Baixa o CSV e decodifica (windows-1252/latin1, formato padrão da Caixa)."""
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (compatible; painel-imoveis-caixa/1.0)"
    })
    with urllib.request.urlopen(req, timeout=60) as resp:
        raw = resp.read()
    # mirror serve windows-1252; Caixa usa latin1 (compatíveis para PT-BR)
    try:
        return raw.decode("windows-1252")
    except (UnicodeDecodeError, LookupError):
        try:
            return raw.decode("latin1")
        except UnicodeDecodeError:
            return raw.decode("utf-8", errors="replace")


def fetch_uf_csv(uf: str) -> str:
    """Baixa o CSV de uma UF — tenta mirror primeiro, cai no site da Caixa."""
    mirror_url = f"{MIRROR_BASE}/Lista_imoveis_{uf}.csv"
    caixa_url  = f"{CAIXA_BASE}/Lista_imoveis_{uf}.csv"

    try:
        print(f"  [{uf}] mirror ...", file=sys.stderr, end=" ", flush=True)
        text = fetch_csv_text(mirror_url, uf)
        print("OK", file=sys.stderr)
        return text
    except Exception as e:
        print(f"falhou ({e}) — tentando Caixa diretamente ...", file=sys.stderr, end=" ", flush=True)

    try:
        text = fetch_csv_text(caixa_url, uf)
        print("OK", file=sys.stderr)
        return text
    except Exception as e:
        print(f"falhou ({e}) — pulando UF {uf}.", file=sys.stderr)
        return ""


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
        raise ValueError("Arquivo CSV vazio ou em formato inesperado.")

    gen_date = None
    m = re.search(r"(\d{2}/\d{2}/\d{4})", lines[0])
    if m:
        gen_date = m.group(1)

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
        "cod": col_index("imóvel", "imovel"),
        "uf": col_index("uf"),
        "cidade": col_index("cidade"),
        "bairro": col_index("bairro"),
        "endereco": col_index("endereço", "endereco"),
        "preco": col_index("preço", "preco"),
        "avaliacao": col_index("avaliação", "avaliacao"),
        "desconto": col_index("desconto"),
        "financiamento": col_index("financiamento"),
        "descricao": col_index("descrição", "descricao"),
        "modalidade": col_index("modalidade"),
        "link": col_index("link"),
    }

    if idx["cod"] == -1 or idx["preco"] == -1 or idx["cidade"] == -1:
        raise ValueError("Não foi possível identificar as colunas esperadas no CSV.")

    rows = []
    for line in lines[header_idx + 1:]:
        cols = line.split(";")
        if len(cols) < 3:
            continue
        cod_raw = cols[idx["cod"]].strip()
        if not cod_raw or not re.search(r"\d", cod_raw):
            continue

        desc = cols[idx["descricao"]].strip() if idx["descricao"] != -1 else ""
        parsed = parse_descricao(desc)

        desconto = None
        if idx["desconto"] != -1:
            draw = cols[idx["desconto"]].strip()
            if draw:
                try:
                    desconto = float(draw.replace(",", ".")) / 100
                except ValueError:
                    desconto = None

        rows.append({
            "cod": re.sub(r"\D", "", cod_raw),
            "uf": cols[idx["uf"]].strip() if idx["uf"] != -1 else "",
            "cidade": cols[idx["cidade"]].strip(),
            "bairro": cols[idx["bairro"]].strip() if idx["bairro"] != -1 else "",
            "endereco": cols[idx["endereco"]].strip() if idx["endereco"] != -1 else "",
            "tipo": parsed["tipo"],
            "area": parsed["area"],
            "area_priv": parsed["area_priv"],
            "quartos": parsed["quartos"],
            "vagas": parsed["vagas"],
            "preco": parse_br_number(cols[idx["preco"]]),
            "avaliacao": parse_br_number(cols[idx["avaliacao"]]) if idx["avaliacao"] != -1 else None,
            "desconto": desconto,
            "financiamento": cols[idx["financiamento"]].strip() if idx["financiamento"] != -1 else "",
            "modalidade": cols[idx["modalidade"]].strip() if idx["modalidade"] != -1 else "",
            "link": cols[idx["link"]].strip() if idx["link"] != -1 else "",
        })

    return rows, gen_date


def fetch_mirror_release_date() -> str | None:
    """Busca a data do último release do mirror via API do GitHub."""
    api_url = "https://api.github.com/repos/vinirib/caixa-csv-mirror/releases/latest"
    try:
        req = urllib.request.Request(api_url, headers={
            "User-Agent": "painel-imoveis-caixa/1.0",
            "Accept": "application/vnd.github+json",
        })
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read())
        # published_at vem no formato ISO 8601
        published = data.get("published_at", "")
        if published:
            dt = datetime.fromisoformat(published.replace("Z", "+00:00"))
            return dt.strftime("%d/%m/%Y %H:%M")
    except Exception as e:
        print(f"  Aviso: não foi possível buscar data do mirror ({e})", file=sys.stderr)
    return None


def main():
    print(f"Baixando CSVs por UF via mirror do GitHub ...", file=sys.stderr)

    os.makedirs(DATA_DIR, exist_ok=True)

    # busca data do último release do mirror (reflete quando o mirror baixou da Caixa)
    mirror_date = fetch_mirror_release_date()
    if mirror_date:
        print(f"  Data do mirror: {mirror_date}", file=sys.stderr)

    all_rows = []
    ufs_meta = []
    gen_date = None

    for uf in UFS:
        text = fetch_uf_csv(uf)
        if not text.strip():
            continue

        try:
            rows, gd = parse_csv(text)
        except Exception as e:
            print(f"  [{uf}] erro ao processar CSV: {e}", file=sys.stderr)
            continue

        if not rows:
            print(f"  [{uf}] nenhum imóvel encontrado — pulando.", file=sys.stderr)
            continue

        # usa a primeira data de geração encontrada como referência
        if gen_date is None and gd:
            gen_date = gd

        fname = f"{uf}.json"
        with open(os.path.join(DATA_DIR, fname), "w", encoding="utf-8") as f:
            json.dump(rows, f, ensure_ascii=False, separators=(",", ":"))

        ufs_meta.append({"uf": uf, "count": len(rows), "file": f"{DATA_DIR}/{fname}"})
        all_rows.extend(rows)
        print(f"  [{uf}] {len(rows)} imóveis salvos.", file=sys.stderr)

    if not all_rows:
        raise SystemExit("Nenhum imóvel encontrado em nenhuma UF — abortando para não sobrescrever a base atual.")

    index = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        # prefere data do mirror (quando foi baixado da Caixa); cai na data declarada no CSV
        "source_date": mirror_date or gen_date,
        "total_count": len(all_rows),
        "ufs": ufs_meta,
    }

    with open(OUTPUT_PATH, "w", encoding="utf-8") as f:
        json.dump(index, f, ensure_ascii=False, separators=(",", ":"))

    print(f"\nOK: {len(all_rows)} imóveis em {len(ufs_meta)} UFs "
          f"(pasta {DATA_DIR}/) + índice {OUTPUT_PATH} "
          f"(data de geração da fonte: {gen_date})", file=sys.stderr)


if __name__ == "__main__":
    main()
