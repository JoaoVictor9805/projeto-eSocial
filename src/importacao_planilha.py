import logging
import re
from pathlib import Path

import openpyxl

from src.perfil_esocial import normalizar_cnpj
from src.repositorio_sqlite import RepositorioESocial

logger = logging.getLogger("RoboESocial")


def ler_empresas_de_xlsx(caminho: Path | str) -> tuple[list[tuple[str, str]], int]:
    """Lê colunas 'Empresas' e 'CNPJ' de um arquivo .xlsx, retornando ([(cnpj, razao)], ignoradas)."""
    wb = openpyxl.load_workbook(caminho, data_only=True, read_only=True)
    try:
        abas = [wb.active] + [wb[nome] for nome in wb.sheetnames if wb[nome] is not wb.active]
        idx_emp: int | None = None
        idx_cnpj: int | None = None
        aba_encontrada = None
        linha_cabecalho = 0

        for ws in abas:
            for num_linha, row in enumerate(ws.iter_rows(max_row=30, values_only=True), start=1):
                cab = {
                    i: str(val).strip().lower()
                    for i, val in enumerate(row)
                    if val is not None and str(val).strip()
                }
                cand_emp = next((i for i, txt in cab.items() if txt in ("empresas", "empresa")), None)
                cand_cnpj = next((i for i, txt in cab.items() if txt == "cnpj"), None)
                if cand_emp is not None and cand_cnpj is not None:
                    idx_emp, idx_cnpj = cand_emp, cand_cnpj
                    aba_encontrada = ws
                    linha_cabecalho = num_linha
                    break
            if aba_encontrada is not None:
                break

        if aba_encontrada is None or idx_emp is None or idx_cnpj is None:
            raise ValueError('Colunas "Empresas" e "CNPJ" não encontradas na planilha.')

        registros: list[tuple[str, str]] = []
        cnpjs_vistos: set[str] = set()
        ignoradas = 0
        for num_linha, row in enumerate(
            aba_encontrada.iter_rows(min_row=linha_cabecalho + 1, values_only=True),
            start=linha_cabecalho + 1,
        ):
            raw_emp = row[idx_emp] if idx_emp < len(row) else None
            raw_cnpj = row[idx_cnpj] if idx_cnpj < len(row) else None
            razao = str(raw_emp or "").strip()

            if raw_cnpj is None or str(raw_cnpj).strip() == "":
                if razao:
                    ignoradas += 1
                    logger.warning(f"[IMPORTACAO] Linha {num_linha} ('{razao}') ignorada: CNPJ vazio.")
                continue

            if isinstance(raw_cnpj, bool):
                ignoradas += 1
                logger.warning(f"[IMPORTACAO] Linha {num_linha} ('{razao}') ignorada: CNPJ booleano.")
                continue
            if isinstance(raw_cnpj, float):
                if not raw_cnpj.is_integer():
                    ignoradas += 1
                    logger.warning(
                        f"[IMPORTACAO] Linha {num_linha} ('{razao}') ignorada: CNPJ decimal ({raw_cnpj})."
                    )
                    continue
                cnpj_str = str(int(raw_cnpj))
            elif isinstance(raw_cnpj, int):
                cnpj_str = str(raw_cnpj)
            else:
                cnpj_str = str(raw_cnpj).strip()

            digitos = re.sub(r"\D", "", cnpj_str)
            if isinstance(raw_cnpj, (int, float)) and 0 < len(digitos) < 14:
                digitos = digitos.zfill(14)

            try:
                digitos_ok, _ = normalizar_cnpj(digitos)
            except ValueError as exc:
                ignoradas += 1
                logger.warning(f"[IMPORTACAO] Linha {num_linha} ('{razao}') ignorada: {exc}")
                continue

            if digitos_ok in cnpjs_vistos:
                ignoradas += 1
                logger.warning(
                    f"[IMPORTACAO] Linha {num_linha} ('{razao}') ignorada: CNPJ {digitos_ok} duplicado na planilha."
                )
                continue

            cnpjs_vistos.add(digitos_ok)
            registros.append((digitos_ok, razao))

        return registros, ignoradas
    finally:
        wb.close()


def importar_empresas_planilha(caminho: Path | str, repo: RepositorioESocial) -> tuple[int, int]:
    """Lê a planilha .xlsx e grava as empresas válidas no banco, retornando (importadas, ignoradas)."""
    registros, ignoradas = ler_empresas_de_xlsx(caminho)
    if not registros:
        return 0, ignoradas
    total = repo.upsert_empresas_lote(registros)
    return total, ignoradas
