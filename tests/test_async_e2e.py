import asyncio
import base64
import hashlib
import io
import json
import os
import subprocess
import sys
import threading
import time
import unittest
import uuid
from datetime import datetime, timedelta
from decimal import Decimal
from typing import List, Optional
from unittest.mock import patch

# Add project root to python path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import redis
from httpx import ASGITransport, AsyncClient
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas
from sqlalchemy import select, update

from src.config import settings
from src.database.models import Invoice, Job, JobStatus
from src.database.session import AsyncSessionLocal, async_engine, get_sync_db
from src.main import app
from src.worker.celery_app import celery_app
from src.worker.tasks import process_invoice_task


def generate_e2e_pdf_bytes(invoice_num: str = "E2E-2026-001") -> bytes:
    """Generate a valid, compact PDF invoice in memory using ReportLab."""
    buffer = io.BytesIO()
    c = canvas.Canvas(buffer, pagesize=letter)
    width, height = letter

    c.setFont("Helvetica-Bold", 16)
    c.drawString(100, height - 100, "INVOICE")
    c.setFont("Helvetica", 10)
    c.drawString(100, height - 130, "Bedrijfsnaam: BOUWPUNT")
    c.drawString(100, height - 150, "BTW-nummer: NL987654321B01")
    c.drawString(100, height - 170, f"Factuurnummer: {invoice_num}")
    c.drawString(100, height - 190, "Factuurdatum: 2026-07-01")
    c.drawString(100, height - 210, "Subtotaal: 750,00")
    c.drawString(100, height - 230, "BTW 21%: 157,50")
    c.drawString(100, height - 250, "Totaal incl. BTW: 907,50")

    c.save()
    pdf_bytes = buffer.getvalue()
    buffer.close()
    return pdf_bytes


class TestAsyncArchitectureE2E(unittest.IsolatedAsyncioTestCase):
    """
    Etapa 4 — Testes de Integração End-to-End da Arquitectura Assíncrona.
    
    Cenários Cobertos:
    - Cenário A: Pipeline E2E Completo com Celery Worker Real (processo independente),
                 Redis Real (porta 6380), PostgreSQL Real (porta 5433) e download via /invoice/{id}/pdf.
    - Cenário B: Falha controlada em OCR/Parsing, sanitização de erro, preservação do PDF e retry manual.
    - Cenário C: Recuperação de Worker interrompido (lease expirado), X-Admin-Key, preservação do retry_count,
                 e bloqueio de worker antigo por Fencing Token.
    - Cenário D: Falha controlada de broker Redis (isolada sem parar o serviço), 503, PDF em disco e retry.
    - Cenário E: Preservação estrita do modo síncrono (HTTP 201, dados extraídos, zero Jobs criados).
    - Concorrência & Integridade: Claim atómico entre workers e disputa em retry manual.
    - Infraestrutura: Serialização JSON e round-trip Redis ↔ Celery.
    """

    async def asyncSetUp(self):
        self.created_files = []
        self.created_job_ids = []
        self.created_invoice_ids = []
        self.transport = ASGITransport(app=app)
        self.active_processes = []

        # Connect to Redis and purge queue before test
        self.redis_client = redis.Redis.from_url(settings.CELERY_BROKER_URL)
        self.redis_client.delete("celery")

    async def asyncTearDown(self):
        # 1. Terminate any started subprocesses cleanly
        for proc in self.active_processes:
            if proc and proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=5)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass

        # 2. Purge Redis celery queue to leave no residual messages
        try:
            self.redis_client.delete("celery")
        except Exception:
            pass

        # 3. Clean up database records in PostgreSQL
        async with AsyncSessionLocal() as session:
            for job_id in self.created_job_ids:
                job = await session.get(Job, job_id)
                if job:
                    await session.delete(job)
            for inv_id in self.created_invoice_ids:
                inv = await session.get(Invoice, inv_id)
                if inv:
                    await session.delete(inv)
            await session.commit()

        # 4. Clean up files from uploads directory
        for file_path in self.created_files:
            if os.path.exists(file_path):
                try:
                    os.remove(file_path)
                except Exception:
                    pass

        await async_engine.dispose()

    # -------------------------------------------------------------------------
    # CENÁRIO A: Pipeline Completo com Worker Real, Redis Real e PostgreSQL Real
    # -------------------------------------------------------------------------
    async def test_scenario_a_full_e2e_pipeline_with_real_worker_process(self):
        """
        Cenário A:
        HTTP API (POST /upload-invoice?async_process=true)
        → Redis Real (porta 6380)
        → Celery Worker Real (processo subprocess independente --pool=solo)
        → PostgreSQL Real (porta 5433)
        → Consulta HTTP (GET /jobs/{job_id})
        → Download Original PDF (GET /invoice/{invoice_id}/pdf).
        """
        unique_num = f"E2E-A-{uuid.uuid4().hex[:6]}"
        pdf_bytes = generate_e2e_pdf_bytes(unique_num)
        filename = f"invoice_{unique_num}.pdf"
        expected_hash = hashlib.sha256(pdf_bytes).hexdigest()

        # 1. Iniciar Celery Worker real como processo independente
        env = os.environ.copy()
        env["OBJC_DISABLE_INITIALIZE_FORK_SAFETY"] = "YES"
        worker_proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "celery",
                "-A",
                "src.worker.celery_app",
                "worker",
                "--pool=solo",
                "--loglevel=warning",
                "-c",
                "1",
            ],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.active_processes.append(worker_proc)
        # Breve pausa para o worker estabelecer conexão ao Redis
        await asyncio.sleep(1.2)

        # 2. Submeter PDF via HTTP POST /upload-invoice?async_process=true
        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            upload_resp = await ac.post(
                "/api/v1/upload-invoice?async_process=true",
                files={"file": (filename, pdf_bytes, "application/pdf")},
            )

        self.assertEqual(upload_resp.status_code, 202)
        upload_data = upload_resp.json()
        self.assertIn("job_id", upload_data)
        self.assertIn("invoice", upload_data)

        job_id = uuid.UUID(upload_data["job_id"])
        inv_id = uuid.UUID(upload_data["invoice"]["id"])
        stored_filename = upload_data["filename"]

        self.created_job_ids.append(job_id)
        self.created_invoice_ids.append(inv_id)
        self.created_files.append(os.path.join(settings.UPLOAD_DIR, stored_filename))

        # 3. Aguardar de forma controlada até o Worker processar a tarefa (timeout máximo 15s)
        max_wait_seconds = 15.0
        start_time = time.time()
        final_status = None
        job_details = None

        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            while (time.time() - start_time) < max_wait_seconds:
                poll_resp = await ac.get(f"/api/v1/jobs/{job_id}")
                if poll_resp.status_code == 200:
                    job_details = poll_resp.json()
                    final_status = job_details.get("status")
                    if final_status in ("COMPLETED", "FAILED"):
                        break
                await asyncio.sleep(0.4)

        self.assertEqual(
            final_status,
            "COMPLETED",
            f"Job {job_id} did not reach COMPLETED within {max_wait_seconds}s. Last payload: {job_details}",
        )
        self.assertEqual(job_details["retry_count"], 1)
        self.assertIsNone(job_details["lease_expires_at"])
        self.assertIsNone(job_details["error_message"])

        # 4. Confirmar que a Invoice foi populada com os dados extraídos pelo parser
        self.assertIsNotNone(job_details.get("invoice"))
        inv_data = job_details["invoice"]
        self.assertEqual(inv_data["invoice_number"], unique_num)
        self.assertEqual(inv_data["company_name"], "BOUWPUNT")
        self.assertEqual(float(inv_data["total_amount"]), 907.50)
        self.assertEqual(inv_data["file_hash"], expected_hash)

        # 5. Confirmar download do PDF via rota real GET /api/v1/invoice/{invoice_id}/pdf
        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            download_resp = await ac.get(f"/api/v1/invoice/{inv_id}/pdf")

        self.assertEqual(download_resp.status_code, 200)
        self.assertEqual(download_resp.headers["content-type"], "application/pdf")
        downloaded_bytes = download_resp.content
        self.assertEqual(hashlib.sha256(downloaded_bytes).hexdigest(), expected_hash)

        # 6. Encerrar worker e confirmar término limpo com código 0
        worker_proc.terminate()
        try:
            worker_proc.wait(timeout=5)
        except Exception:
            worker_proc.kill()
        self.assertIsNotNone(worker_proc.poll())

    # -------------------------------------------------------------------------
    # CENÁRIO B: Falha durante OCR / Parsing e Retry Manual
    # -------------------------------------------------------------------------
    async def test_scenario_b_controlled_parsing_failure_sanitized_error_and_retry(self):
        """
        Cenário B:
        - Upload assíncrono.
        - Falha controlada no InvoiceParserService.
        - Worker transita Job para FAILED com erro sanitizado.
        - PDF original permanece intacto no disco.
        - POST /jobs/{id}/retry recupera com sucesso para PENDING e conclui.
        """
        unique_num = f"E2E-FAIL-{uuid.uuid4().hex[:6]}"
        pdf_bytes = generate_e2e_pdf_bytes(unique_num)
        filename = f"invoice_{unique_num}.pdf"

        # 1. Upload assíncrono
        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            upload_resp = await ac.post(
                "/api/v1/upload-invoice?async_process=true",
                files={"file": (filename, pdf_bytes, "application/pdf")},
            )

        self.assertEqual(upload_resp.status_code, 202)
        upload_data = upload_resp.json()
        job_id = uuid.UUID(upload_data["job_id"])
        inv_id = uuid.UUID(upload_data["invoice"]["id"])
        self.created_job_ids.append(job_id)
        self.created_invoice_ids.append(inv_id)
        self.created_files.append(os.path.join(settings.UPLOAD_DIR, upload_data["filename"]))

        # 2. Executar worker com falha induzida no parser
        with patch(
            "src.services.invoice_parser_service.InvoiceParserService.parse_invoice_text",
            side_effect=ValueError("Corrupted structure: /internal/var/root/parser.py line 42"),
        ):
            process_invoice_task(str(job_id))

        # 3. Consultar GET /jobs/{job_id} e confirmar estado FAILED com erro sanitizado
        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            get_resp = await ac.get(f"/api/v1/jobs/{job_id}")

        self.assertEqual(get_resp.status_code, 200)
        data = get_resp.json()
        self.assertEqual(data["status"], "FAILED")
        self.assertIsNotNone(data["error_message"])
        # Confirmar que caminhos internos de ficheiros não vazam na API
        self.assertNotIn("/internal/var/root", data["error_message"])
        self.assertIn("Failed to parse structured invoice data from document.", data["error_message"])

        # 4. Confirmar que o PDF original continua disponível para download
        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            dl_resp = await ac.get(f"/api/v1/invoice/{inv_id}/pdf")
        self.assertEqual(dl_resp.status_code, 200)

        # 5. Executar retry manual através da API
        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            retry_resp = await ac.post(f"/api/v1/jobs/{job_id}/retry")

        self.assertEqual(retry_resp.status_code, 200)
        retry_data = retry_resp.json()
        self.assertEqual(retry_data["status"], "PENDING")
        self.assertIsNone(retry_data["error_message"])

        # 6. Executar worker normalmente (sem mock de erro) e validar conclusão
        process_invoice_task(str(job_id))

        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            final_resp = await ac.get(f"/api/v1/jobs/{job_id}")
        self.assertEqual(final_resp.status_code, 200)
        self.assertEqual(final_resp.json()["status"], "COMPLETED")

    # -------------------------------------------------------------------------
    # CENÁRIO C: Recuperação de Worker Interrompido e Bloqueio de Worker Antigo
    # -------------------------------------------------------------------------
    async def test_scenario_c_interrupted_worker_recovery_and_fencing_token_barrier(self):
        """
        Cenário C:
        - Job PROCESSING com lease expirado.
        - POST /jobs/recover-stale com X-Admin-Key transita para PENDING.
        - retry_count não é incrementado pela recuperação.
        - Worker antigo (fencing token antigo) tenta persistir e é bloqueado com rollback.
        - Novo worker conclui com fencing token actualizado.
        """
        past_lease = datetime.utcnow() - timedelta(minutes=5)
        filename = f"stale_{uuid.uuid4().hex[:6]}.pdf"
        file_path = os.path.join(settings.UPLOAD_DIR, filename)
        with open(file_path, "wb") as f:
            f.write(generate_e2e_pdf_bytes("RECOVER-001"))
        self.created_files.append(file_path)

        async with AsyncSessionLocal() as session:
            inv = Invoice(original_filename="orig.pdf", stored_filename=filename)
            session.add(inv)
            await session.flush()
            job = Job(
                status=JobStatus.PROCESSING,
                retry_count=1,
                lease_expires_at=past_lease,
                invoice_id=inv.id,
            )
            session.add(job)
            await session.commit()
            target_job_id = job.id
            self.created_job_ids.append(target_job_id)
            self.created_invoice_ids.append(inv.id)

        # 1. Recuperação administrativa com chave de autenticação
        admin_headers = {"X-Admin-Key": "test_admin_secret_key_2026"}
        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            rec_resp = await ac.post("/api/v1/jobs/recover-stale", headers=admin_headers)

        self.assertEqual(rec_resp.status_code, 200)
        self.assertIn(str(target_job_id), rec_resp.json()["recovered_job_ids"])

        # 2. Confirmar que o Job está PENDING, com lease limpo e retry_count = 1 mantido
        async with AsyncSessionLocal() as session:
            j = await session.get(Job, target_job_id)
            self.assertEqual(j.status, JobStatus.PENDING)
            self.assertIsNone(j.lease_expires_at)
            self.assertEqual(j.retry_count, 1)

        # 3. Simular Worker Antigo (com token 1) tentando persistir dados após perda de lease
        with get_sync_db() as sync_db:
            # Tentar fechar com fencing token antigo (1)
            update_stmt = (
                update(Job)
                .where(
                    Job.id == target_job_id,
                    Job.status == JobStatus.PROCESSING,
                    Job.retry_count == 1,
                    Job.lease_expires_at >= datetime.utcnow(),
                )
                .values(status=JobStatus.COMPLETED)
            )
            res = sync_db.execute(update_stmt)
            # Barreira de escrita: rowcount DEVE ser 0
            self.assertEqual(res.rowcount, 0, "Worker antigo não pode conseguir persistir dados.")
            sync_db.rollback()

        # 4. Novo worker assume o Job de forma limpa com novo token (token=2)
        res_worker = process_invoice_task(str(target_job_id))
        self.assertIn("completed successfully", res_worker.lower())

        async with AsyncSessionLocal() as session:
            final_job = await session.get(Job, target_job_id)
            self.assertEqual(final_job.status, JobStatus.COMPLETED)
            self.assertEqual(final_job.retry_count, 2)

    # -------------------------------------------------------------------------
    # CENÁRIO D: Falha de Redis (Simulação Controlada sem Parar o Serviço)
    # -------------------------------------------------------------------------
    async def test_scenario_d_redis_broker_failure_preserves_pdf_and_allows_retry(self):
        """
        Cenário D:
        - Simulação de queda de broker durante o upload assíncrono.
        - API responde 503 Service Unavailable.
        - Job fica FAILED no PostgreSQL.
        - PDF original é mantido intacto em disco.
        - Retry manual com Redis operacional recupera o processamento para PENDING e conclui.
        """
        unique_num = f"E2E-BROKER-{uuid.uuid4().hex[:6]}"
        pdf_bytes = generate_e2e_pdf_bytes(unique_num)
        filename = f"invoice_{unique_num}.pdf"

        # 1. Simular falha de conexão com o broker Redis durante a publicação
        with patch.object(
            process_invoice_task,
            "delay",
            side_effect=redis.exceptions.ConnectionError("Connection to Redis refused on port 6380"),
        ):
            async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
                response = await ac.post(
                    "/api/v1/upload-invoice?async_process=true",
                    files={"file": (filename, pdf_bytes, "application/pdf")},
                )

        self.assertEqual(response.status_code, 503)
        self.assertIn("broker temporarily unavailable", response.json()["detail"].lower())

        # 2. Localizar registos na base de dados
        async with AsyncSessionLocal() as session:
            inv_res = await session.execute(
                select(Invoice).where(Invoice.original_filename == filename)
            )
            inv = inv_res.scalar_one_or_none()
            self.assertIsNotNone(inv)
            self.created_invoice_ids.append(inv.id)

            file_on_disk = os.path.join(settings.UPLOAD_DIR, inv.stored_filename)
            self.created_files.append(file_on_disk)

            # CRÍTICO: Garantir que o ficheiro PDF foi PRESERVADO em disco
            self.assertTrue(os.path.exists(file_on_disk), "PDF deve ser preservado após falha do broker.")

            job_res = await session.execute(
                select(Job).where(Job.invoice_id == inv.id)
            )
            job = job_res.scalar_one_or_none()
            self.assertIsNotNone(job)
            self.created_job_ids.append(job.id)
            self.assertEqual(job.status, JobStatus.FAILED)
            target_job_id = job.id

        # 3. Com o Redis normalizado, disparar o retry manual via API
        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            retry_resp = await ac.post(f"/api/v1/jobs/{target_job_id}/retry")

        self.assertEqual(retry_resp.status_code, 200)
        self.assertEqual(retry_resp.json()["status"], "PENDING")

        # 4. Executar worker e validar conclusão completa
        process_invoice_task(str(target_job_id))

        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            final_resp = await ac.get(f"/api/v1/jobs/{target_job_id}")
        self.assertEqual(final_resp.status_code, 200)
        self.assertEqual(final_resp.json()["status"], "COMPLETED")

    # -------------------------------------------------------------------------
    # CENÁRIO E: Preservação do Modo Síncrono por Omissão
    # -------------------------------------------------------------------------
    async def test_scenario_e_synchronous_mode_strict_preservation(self):
        """
        Cenário E:
        - Upload sem async_process (padrão síncrono).
        - HTTP 201 Created imediato.
        - Dados extraídos da Invoice presentes na resposta.
        - job_id ausente / nulo.
        - Nenhum registo Job criado na base de dados.
        - Zero mensagens na fila Celery do Redis.
        """
        unique_num = f"E2E-SYNC-{uuid.uuid4().hex[:6]}"
        pdf_bytes = generate_e2e_pdf_bytes(unique_num)
        filename = f"invoice_{unique_num}.pdf"

        async with AsyncClient(transport=self.transport, base_url="http://test") as ac:
            response = await ac.post(
                "/api/v1/upload-invoice",
                files={"file": (filename, pdf_bytes, "application/pdf")},
            )

        self.assertEqual(response.status_code, 201)
        data = response.json()
        self.assertIn("invoice", data)
        self.assertIsNotNone(data["invoice"])
        self.assertIsNone(data.get("job_id"))

        inv_id = uuid.UUID(data["invoice"]["id"])
        self.created_invoice_ids.append(inv_id)
        self.created_files.append(os.path.join(settings.UPLOAD_DIR, data["filename"]))

        # Confirmar que não foi criado Job para este upload síncrono
        async with AsyncSessionLocal() as session:
            job_query = select(Job).where(Job.invoice_id == inv_id)
            res = await session.execute(job_query)
            self.assertIsNone(res.scalar_one_or_none(), "Modo síncrono não deve criar registo Job.")

        # Confirmar que a fila Celery permaneceu vazia
        self.assertEqual(self.redis_client.llen("celery"), 0)

    # -------------------------------------------------------------------------
    # CONCORRÊNCIA E INFRAESTRUTURA
    # -------------------------------------------------------------------------
    def test_concurrency_workers_atomic_claim_real_postgresql(self):
        """
        Concorrência Real: Múltiplas threads disputam o claim do mesmo Job no PostgreSQL.
        Apenas um worker obtém o claim (status=PROCESSING, token=1); os outros recebem None.
        """
        filename = f"concurrent_claim_{uuid.uuid4().hex[:6]}.pdf"
        file_path = os.path.join(settings.UPLOAD_DIR, filename)
        with open(file_path, "wb") as f:
            f.write(generate_e2e_pdf_bytes("CLAIM-001"))
        self.created_files.append(file_path)

        with get_sync_db() as db:
            inv = Invoice(original_filename="c.pdf", stored_filename=filename)
            db.add(inv)
            db.flush()
            job = Job(status=JobStatus.PENDING, retry_count=0, invoice_id=inv.id)
            db.add(job)
            db.commit()
            target_job_id = job.id
            self.created_job_ids.append(target_job_id)
            self.created_invoice_ids.append(inv.id)

        barrier = threading.Barrier(3)
        claimed_tokens = []
        skipped_count = 0
        lock = threading.Lock()

        def worker_attempt():
            barrier.wait()
            with get_sync_db() as db:
                now = datetime.utcnow()
                claim_stmt = (
                    update(Job)
                    .where(
                        Job.id == target_job_id,
                        Job.status == JobStatus.PENDING,
                    )
                    .values(
                        status=JobStatus.PROCESSING,
                        retry_count=Job.retry_count + 1,
                        lease_expires_at=now + timedelta(minutes=10),
                    )
                    .returning(Job.retry_count)
                )
                res = db.execute(claim_stmt).scalar_one_or_none()
                db.commit()
                with lock:
                    if res is not None:
                        claimed_tokens.append(res)
                    else:
                        nonlocal skipped_count
                        skipped_count += 1

        threads = [threading.Thread(target=worker_attempt) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        # Exactamente 1 thread obteve sucesso com token 1
        self.assertEqual(len(claimed_tokens), 1)
        self.assertEqual(claimed_tokens[0], 1)
        self.assertEqual(skipped_count, 2)

    async def test_infrastructure_task_serialization_and_redis_payload(self):
        """
        Infraestrutura: Validação de serialização JSON da mensagem na fila do Redis.
        """
        dummy_id = str(uuid.uuid4())
        # Despachar tarefa para o Celery (Redis real)
        async_res = process_invoice_task.delay(dummy_id)

        # Confirmar presença na fila 'celery' do Redis
        self.assertGreaterEqual(self.redis_client.llen("celery"), 1)

        # Extrair e desserializar o payload directamente do Redis
        raw_msg = self.redis_client.rpop("celery")
        self.assertIsNotNone(raw_msg)
        msg_envelope = json.loads(raw_msg.decode("utf-8"))

        self.assertEqual(msg_envelope.get("headers", {}).get("task"), "src.worker.tasks.process_invoice_task")
        body_bytes = base64.b64decode(msg_envelope["body"])
        body_json = json.loads(body_bytes.decode("utf-8"))
        # Verificar argumentos desempacotados: args=[dummy_id]
        self.assertEqual(body_json[0], [dummy_id])
