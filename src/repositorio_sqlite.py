import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

ROOT_DIR = Path(__file__).resolve().parent.parent
DB_PADRAO = ROOT_DIR / "data" / "esocial.db"
LIMITE_PEDIDOS_DIA_POR_CNPJ = 100
DIAS_EXPIRACAO_LOTE = 8


def _agora_iso() -> str:
    """Retorna data e hora local formatada para registro de auditoria no banco."""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _normalizar_cnpj_basico(cnpj: str) -> tuple[str, str]:
    """Extrai os 14 dígitos do CNPJ e devolve (digitos, formatado)."""
    digitos = re.sub(r"\D", "", str(cnpj or ""))
    if len(digitos) != 14:
        raise ValueError(f"CNPJ inválido: '{cnpj}'. Informe exatamente 14 dígitos.")
    formatado = f"{digitos[:2]}.{digitos[2:5]}.{digitos[5:8]}/{digitos[8:12]}-{digitos[12:]}"
    return digitos, formatado


class RepositorioESocial:
    """Camada de persistência local em SQLite para empresas, lotes e itens de solicitação/download."""

    def __init__(self, db_path: Path | str | None = None):
        self.db_path = Path(db_path) if db_path else DB_PADRAO
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._criar_tabelas()

    @contextmanager
    def _conectar(self) -> Iterator[sqlite3.Connection]:
        """Abre conexão SQLite com Row factory, FKs ativadas e fechamento garantido ao sair."""
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _criar_tabelas(self) -> None:
        """Cria as tabelas `empresas`, `lotes` e `lote_itens` caso ainda não existam."""
        with self._conectar() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS empresas (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    cnpj_digitos TEXT NOT NULL UNIQUE,
                    cnpj_formatado TEXT NOT NULL,
                    razao_social TEXT NOT NULL DEFAULT '',
                    ativo INTEGER NOT NULL DEFAULT 1,
                    criado_em TEXT NOT NULL,
                    atualizado_em TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS lotes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    certificado TEXT NOT NULL,
                    criado_em TEXT NOT NULL,
                    ultima_consulta_em TEXT DEFAULT NULL,
                    pasta_destino TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS lote_itens (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    lote_id INTEGER NOT NULL,
                    cnpj_digitos TEXT NOT NULL,
                    cnpj_formatado TEXT NOT NULL,
                    razao_social TEXT NOT NULL DEFAULT '',
                    data_inicio TEXT NOT NULL,
                    hora_inicio TEXT DEFAULT NULL,
                    data_fim TEXT NOT NULL,
                    hora_fim TEXT DEFAULT NULL,
                    numero_solicitacao TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'Pendente',
                    detalhe_status TEXT NOT NULL DEFAULT '',
                    arquivo_baixado TEXT NOT NULL DEFAULT '',
                    atualizado_em TEXT NOT NULL,
                    FOREIGN KEY (lote_id) REFERENCES lotes(id) ON DELETE CASCADE
                );
                """
            )

    @staticmethod
    def _executar_upsert_empresa(
        conn: sqlite3.Connection,
        digitos: str,
        formatado: str,
        razao: str,
        agora: str,
    ) -> None:
        conn.execute(
            """
            INSERT INTO empresas (cnpj_digitos, cnpj_formatado, razao_social, ativo, criado_em, atualizado_em)
            VALUES (?, ?, ?, 1, ?, ?)
            ON CONFLICT(cnpj_digitos) DO UPDATE SET
                razao_social = CASE
                    WHEN excluded.razao_social <> '' THEN excluded.razao_social
                    ELSE empresas.razao_social
                END,
                ativo = 1,
                atualizado_em = excluded.atualizado_em
            """,
            (digitos, formatado, razao, agora, agora),
        )

    def upsert_empresa(self, cnpj: str, razao_social: str = "") -> dict[str, Any]:
        """Insere uma empresa ou atualiza a razão social caso o CNPJ já exista."""
        digitos, formatado = _normalizar_cnpj_basico(cnpj)
        razao = str(razao_social or "").strip()
        agora = _agora_iso()

        with self._conectar() as conn:
            self._executar_upsert_empresa(conn, digitos, formatado, razao, agora)
            row = conn.execute(
                "SELECT * FROM empresas WHERE cnpj_digitos = ?",
                (digitos,),
            ).fetchone()
        return dict(row)

    def upsert_empresas_lote(self, registros: list[tuple[str, str]]) -> int:
        """Insere ou atualiza várias empresas (cnpj, razao_social) em uma única transação."""
        if not registros:
            return 0
        agora = _agora_iso()
        total = 0
        with self._conectar() as conn:
            for cnpj, razao_social in registros:
                digitos, formatado = _normalizar_cnpj_basico(cnpj)
                razao = str(razao_social or "").strip()
                self._executar_upsert_empresa(conn, digitos, formatado, razao, agora)
                total += 1
        return total

    def listar_empresas(self, apenas_ativas: bool = True) -> list[dict[str, Any]]:
        """Lista as empresas cadastradas ordenadas por razão social e CNPJ."""
        sql = "SELECT * FROM empresas"
        if apenas_ativas:
            sql += " WHERE ativo = 1"
        sql += " ORDER BY CASE WHEN razao_social = '' THEN 1 ELSE 0 END, razao_social, cnpj_digitos"

        with self._conectar() as conn:
            rows = conn.execute(sql).fetchall()
        return [dict(r) for r in rows]

    def criar_lote(
        self,
        certificado: str,
        itens: list[dict[str, Any]],
        pasta_destino: str = "",
    ) -> int:
        """Cria um novo lote e todos os seus itens dentro de uma única transação."""
        if not itens:
            raise ValueError("Não é possível criar um lote sem itens.")

        agora = _agora_iso()
        with self._conectar() as conn:
            cursor = conn.execute(
                """
                INSERT INTO lotes (certificado, criado_em, pasta_destino)
                VALUES (?, ?, ?)
                """,
                (str(certificado or "").strip(), agora, str(pasta_destino or "").strip()),
            )
            lote_id = int(cursor.lastrowid)

            for item in itens:
                digitos, formatado = _normalizar_cnpj_basico(item["cnpj"])
                conn.execute(
                    """
                    INSERT INTO lote_itens (
                        lote_id, cnpj_digitos, cnpj_formatado, razao_social,
                        data_inicio, hora_inicio, data_fim, hora_fim,
                        status, atualizado_em
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'Pendente', ?)
                    """,
                    (
                        lote_id,
                        digitos,
                        formatado,
                        str(item.get("razao_social") or "").strip(),
                        item["data_inicio"],
                        item.get("hora_inicio"),
                        item["data_fim"],
                        item.get("hora_fim"),
                        agora,
                    ),
                )
        return lote_id

    def atualizar_item_solicitacao(
        self,
        item_id: int,
        status: str,
        numero_solicitacao: str = "",
        detalhe_status: str = "",
        razao_social: str = "",
    ) -> None:
        """Atualiza o resultado da etapa de solicitação (e grava a razão social descoberta na Home)."""
        agora = _agora_iso()
        with self._conectar() as conn:
            conn.execute(
                """
                UPDATE lote_itens
                SET status = ?,
                    numero_solicitacao = CASE
                        WHEN ? <> '' THEN ?
                        ELSE numero_solicitacao
                    END,
                    detalhe_status = ?,
                    razao_social = CASE
                        WHEN ? <> '' THEN ?
                        ELSE razao_social
                    END,
                    atualizado_em = ?
                WHERE id = ?
                """,
                (
                    status,
                    numero_solicitacao,
                    numero_solicitacao,
                    detalhe_status,
                    razao_social,
                    razao_social,
                    agora,
                    item_id,
                ),
            )

    def atualizar_item_download(
        self,
        item_id: int,
        status: str,
        detalhe_status: str = "",
        arquivo_baixado: str = "",
    ) -> None:
        """Atualiza o status retornado pela consulta de download e o caminho do arquivo salvo."""
        agora = _agora_iso()
        with self._conectar() as conn:
            conn.execute(
                """
                UPDATE lote_itens
                SET status = ?,
                    detalhe_status = ?,
                    arquivo_baixado = CASE
                        WHEN ? <> '' THEN ?
                        ELSE arquivo_baixado
                    END,
                    atualizado_em = ?
                WHERE id = ?
                """,
                (status, detalhe_status, arquivo_baixado, arquivo_baixado, agora, item_id),
            )

    def marcar_consulta_lote(self, lote_id: int, pasta_destino: str = "") -> None:
        """Registra o timestamp da última consulta realizada no lote e a pasta de destino."""
        agora = _agora_iso()
        with self._conectar() as conn:
            conn.execute(
                """
                UPDATE lotes
                SET ultima_consulta_em = ?,
                    pasta_destino = CASE
                        WHEN ? <> '' THEN ?
                        ELSE pasta_destino
                    END
                WHERE id = ?
                """,
                (agora, pasta_destino, pasta_destino, lote_id),
            )

    def listar_lotes_resumo(self) -> list[dict[str, Any]]:
        """Retorna os lotes do mais recente para o mais antigo com contadores por status."""
        sql = """
        SELECT
            l.id,
            l.certificado,
            l.criado_em,
            l.ultima_consulta_em,
            l.pasta_destino,
            COUNT(i.id) AS total_itens,
            SUM(CASE WHEN i.status = 'Baixado' THEN 1 ELSE 0 END) AS total_baixados,
            SUM(CASE WHEN i.status LIKE 'Erro%' THEN 1 ELSE 0 END) AS total_erros,
            SUM(CASE WHEN i.status NOT IN ('Baixado') AND i.status NOT LIKE 'Erro%' THEN 1 ELSE 0 END) AS total_pendentes
        FROM lotes l
        LEFT JOIN lote_itens i ON i.lote_id = l.id
        GROUP BY l.id
        ORDER BY l.id DESC
        """
        with self._conectar() as conn:
            rows = conn.execute(sql).fetchall()
        return [dict(r) for r in rows]

    def obter_itens_lote(self, lote_id: int) -> list[dict[str, Any]]:
        """Retorna todos os itens de um lote específico na ordem de criação."""
        with self._conectar() as conn:
            rows = conn.execute(
                "SELECT * FROM lote_itens WHERE lote_id = ? ORDER BY id ASC",
                (lote_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def contar_pedidos_hoje_por_cnpj(self, cnpjs: list[str] | None = None) -> dict[str, int]:
        """Conta quantos pedidos válidos (não-Erro/não-Cancelado) foram registrados hoje por CNPJ."""
        hoje = datetime.now().strftime("%Y-%m-%d")
        with self._conectar() as conn:
            rows = conn.execute(
                """
                SELECT i.cnpj_digitos, COUNT(i.id) AS total
                FROM lote_itens i
                JOIN lotes l ON l.id = i.lote_id
                WHERE substr(l.criado_em, 1, 10) = ?
                  AND i.status NOT LIKE 'Erro%'
                  AND i.status <> 'Cancelado'
                GROUP BY i.cnpj_digitos
                """,
                (hoje,),
            ).fetchall()
        contagem = {r["cnpj_digitos"]: int(r["total"]) for r in rows}
        if cnpjs is not None:
            return {c: contagem.get(c, 0) for c in cnpjs}
        return contagem

    def expirar_lotes_antigos(self, dias_limite: int = DIAS_EXPIRACAO_LOTE) -> int:
        """Marca como 'Indisponível' itens pendentes/solicitados de lotes com `dias_limite` ou mais dias."""
        hoje = datetime.now().date()
        agora = _agora_iso()
        lotes_expirados: list[int] = []
        with self._conectar() as conn:
            rows = conn.execute("SELECT id, criado_em FROM lotes").fetchall()
            for row in rows:
                try:
                    dt_lote = datetime.strptime(str(row["criado_em"])[:10], "%Y-%m-%d").date()
                except ValueError:
                    continue
                if (hoje - dt_lote).days >= dias_limite:
                    lotes_expirados.append(int(row["id"]))

            if not lotes_expirados:
                return 0

            placeholders = ",".join("?" for _ in lotes_expirados)
            cur = conn.execute(
                f"""
                UPDATE lote_itens
                SET status = 'Indisponível',
                    detalhe_status = 'Prazo de download expirado (lote com 8+ dias).',
                    atualizado_em = ?
                WHERE lote_id IN ({placeholders})
                  AND status IN ('Solicitado', 'Pendente', 'Não localizado')
                """,
                [agora, *lotes_expirados],
            )
            return cur.rowcount
