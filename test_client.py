import os
import sys
import uuid
from typing import Any, Dict, Optional
import requests
from reportlab.pdfgen import canvas
from reportlab.lib.pagesizes import letter

API_BASE_URL = os.getenv("API_BASE_URL", "http://127.0.0.1:8000")
API_URL = f"{API_BASE_URL}/api/v1"
MOCK_FILE_PATH = "mock_invoice.pdf"


def generate_mock_invoice(filename: str) -> str:
    """
    Generate a simple, valid mock PDF invoice using ReportLab.
    
    Includes a unique invoice number and identifier to prevent SHA-256 duplicate
    upload conflicts (HTTP 409) when running the client repeatedly.
    
    Returns:
        The generated invoice number string.
    """
    unique_suffix = uuid.uuid4().hex[:8].upper()
    invoice_number = f"INV-{unique_suffix}"
    order_number = f"PO-{unique_suffix[:6]}"

    c = canvas.Canvas(filename, pagesize=letter)
    width, height = letter

    # Header
    c.setFont("Helvetica-Bold", 20)
    c.drawString(100, height - 100, "INVOICE")

    # Vendor & Invoice Details
    c.setFont("Helvetica-Bold", 12)
    c.drawString(100, height - 130, "Bedrijfsnaam: TechSolutions B.V.")
    c.setFont("Helvetica", 10)
    c.drawString(100, height - 150, "BTW-nummer: NL857621987B01")
    c.drawString(100, height - 170, f"Factuurnummer: {invoice_number}")
    c.drawString(100, height - 190, "Factuurdatum: 2026-05-12")
    c.drawString(100, height - 210, "Vervaldatum: 2026-06-12")
    c.drawString(100, height - 230, f"Order: {order_number}")

    # Addresses
    c.drawString(100, height - 260, "Factuuradres:")
    c.drawString(100, height - 275, "Keizersgracht 421, 1016 EK Amsterdam")
    c.drawString(100, height - 300, "Afleveradres:")
    c.drawString(100, height - 315, "Industrieweg 12, 1014 BA Amsterdam")

    # Line item & Financial Details
    c.drawString(100, height - 345, "Payment Details:")
    c.drawString(100, height - 365, "Subtotaal: 1273.14")
    c.drawString(100, height - 385, "BTW 21%: 267.36")
    c.drawString(100, height - 405, "Totaal incl. BTW: 1540.50")

    # Footer
    c.setFont("Helvetica-Oblique", 10)
    c.drawString(100, height - 440, "Thank you for your business!")

    c.save()
    print(f"Generated mock invoice at '{filename}' (Invoice: {invoice_number})")
    return invoice_number


def check_server_health(base_url: str) -> bool:
    """Verify the API server is up and responsive."""
    print(f"1. Checking API server status at {base_url}...")
    try:
        response = requests.get(f"{base_url}/", timeout=5)
        if response.status_code == 200:
            print("   [OK] Server is reachable and healthy.")
            return True
        print(f"   [WARNING] Server responded with HTTP {response.status_code}: {response.text}")
        return True
    except requests.exceptions.ConnectionError:
        print(f"\n[ERROR] FastAPI server is not running on {base_url}.")
        print("Please start it using: uvicorn src.main:app --reload")
        print("\nNote: Make sure PostgreSQL and Redis are running via Docker:")
        print("docker-compose up -d")
        return False
    except requests.exceptions.Timeout:
        print(f"\n[ERROR] Connection to {base_url} timed out.")
        return False
    except requests.exceptions.RequestException as e:
        print(f"\n[ERROR] Connection check failed: {e}")
        return False


def run_integration_test(mock_file_path: str = MOCK_FILE_PATH) -> None:
    """Execute the end-to-end upload and parse integration test."""
    # Ensure cleanup of local file regardless of how function exits
    try:
        # Step 1: Health check
        if not check_server_health(API_BASE_URL):
            sys.exit(1)

        # Step 2: Generate temporary mock PDF invoice
        print(f"\n2. Generating temporary mock invoice...")
        generate_mock_invoice(mock_file_path)

        # Step 3: Upload the invoice PDF
        upload_url = f"{API_URL}/upload-invoice"
        print(f"\n3. Uploading {mock_file_path} to {upload_url}...")
        try:
            with open(mock_file_path, "rb") as f:
                files = {"file": (os.path.basename(mock_file_path), f, "application/pdf")}
                upload_response = requests.post(upload_url, files=files, timeout=30)
        except requests.exceptions.RequestException as e:
            print(f"\n[ERROR] Network error during upload to {upload_url}: {e}")
            sys.exit(1)

        if upload_response.status_code != 201:
            print(f"\n[ERROR] Upload failed (HTTP {upload_response.status_code}):")
            try:
                err_detail = upload_response.json()
                print(f"  Detail: {err_detail.get('detail', err_detail)}")
            except Exception:
                print(f"  Response: {upload_response.text}")
            sys.exit(1)

        try:
            upload_data: Dict[str, Any] = upload_response.json()
        except Exception as e:
            print(f"\n[ERROR] Failed to decode upload response JSON: {e}")
            print(f"  Raw response: {upload_response.text}")
            sys.exit(1)

        stored_filename: Optional[str] = upload_data.get("filename")
        if not stored_filename:
            print("\n[ERROR] Upload response missing expected 'filename' field.")
            print(f"  Received payload: {upload_data}")
            sys.exit(1)

        print(f"   [OK] Upload successful!")
        print(f"   Server message  : {upload_data.get('message')}")
        print(f"   Stored filename : {stored_filename}")

        # Step 4: Parse the invoice using /parse-invoice
        parse_url = f"{API_URL}/parse-invoice"
        print(f"\n4. Calling {parse_url} with stored filename...")
        parse_payload = {"filename": stored_filename}
        try:
            parse_response = requests.post(
                parse_url,
                json=parse_payload,
                headers={"Content-Type": "application/json"},
                timeout=30,
            )
        except requests.exceptions.RequestException as e:
            print(f"\n[ERROR] Network error during parsing request: {e}")
            sys.exit(1)

        if parse_response.status_code != 200:
            print(f"\n[ERROR] Parsing failed (HTTP {parse_response.status_code}):")
            try:
                err_detail = parse_response.json()
                print(f"  Detail: {err_detail.get('detail', err_detail)}")
            except Exception:
                print(f"  Response: {parse_response.text}")
            sys.exit(1)

        try:
            parse_data: Dict[str, Any] = parse_response.json()
        except Exception as e:
            print(f"\n[ERROR] Failed to decode parse-invoice response JSON: {e}")
            print(f"  Raw response: {parse_response.text}")
            sys.exit(1)

        parsed_invoice: Optional[Dict[str, Any]] = parse_data.get("parsed_invoice")
        if not parsed_invoice:
            print("\n[FAILURE] Response did not contain 'parsed_invoice' object.")
            print(f"  Received payload: {parse_data}")
            sys.exit(1)

        # Step 5: Display available fields in parsed_invoice
        print("\n" + "=" * 60)
        print(" [SUCCESS] Invoice Parsing Complete!")
        print("=" * 60)
        print(f" Server Message : {parse_data.get('message')}")
        print(f" Stored Filename: {parse_data.get('filename')}")
        print("-" * 60)
        print(" Extracted Fields (parsed_invoice):")
        for key, val in parsed_invoice.items():
            display_val = val if val is not None else "(None)"
            print(f"   - {key:<18}: {display_val}")
        print("=" * 60)

    finally:
        # Step 6: Clean up temporary local PDF
        if os.path.exists(mock_file_path):
            try:
                os.remove(mock_file_path)
                print(f"\n[CLEANUP] Removed temporary mock invoice: {mock_file_path}")
            except OSError as cleanup_err:
                print(f"\n[WARNING] Could not remove temporary file {mock_file_path}: {cleanup_err}")


if __name__ == "__main__":
    run_integration_test()

