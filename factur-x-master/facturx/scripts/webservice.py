#! /usr/bin/env python
# Copyright 2020-2023 Alexis de Lattre <alexis.delattre@akretion.com>
# Published under the BSD licence
# REST webservice to generate Factur-X invoice

import argparse
import base64
import logging
import os
import sys
from io import BytesIO
from logging.handlers import RotatingFileHandler
from tempfile import NamedTemporaryFile

import jwt
import requests
from flasgger import Swagger
from flask import Flask, jsonify, request, send_file, render_template_string
from pypdf import PdfReader

from facturx import __version__ as fxversion
from facturx import generate_from_binary, generate_from_file
from facturx.facturx import logger as fxlogger

MAX_ATTACHMENTS = 3  # TODO make it a cmd line option
__author__ = "Alexis de Lattre <alexis.delattre@akretion.com>"
__date__ = "July 2025"
__version__ = "0.2"
app = Flask(__name__)

swagger_template = {
    "swagger": "2.0",
    "info": {
        "title": "PDF/A-3 API",
        "description": "Generate and extract Factur-X/PDF-A3 content",
        "version": __version__,
    },
    "securityDefinitions": {
        "Bearer": {
            "type": "apiKey",
            "name": "Authorization",
            "in": "header",
            "description": "Bearer <JWT token>",
        }
    },
}
swagger_config = {
    "headers": [],
    "specs": [
        {
            "endpoint": "apispec_1",
            "route": "/pdf-a3/apispec.json",
            "rule_filter": lambda rule: True,
            "model_filter": lambda tag: True,
        }
    ],
    "static_url_path": "/flasgger_static",
    "swagger_ui": True,
    "specs_route": "/pdf-a3/apidocs/",
}
Swagger(app, template=swagger_template, config=swagger_config)

UPLOAD_FORM_HTML = """
<!doctype html>
<html lang="en">
  <head>
    <meta charset="utf-8">
    <title>Factur-X Webservice</title>
    <style>
      body { font-family: Arial, sans-serif; margin: 2rem; max-width: 760px; }
      h1 { margin-bottom: 0.5rem; }
      p { line-height: 1.5; }
      form { margin-top: 1.5rem; padding: 1rem; border: 1px solid #ccc; border-radius: 8px; }
      label { display: block; margin-top: 0.9rem; font-weight: bold; }
      input[type=file] { margin-top: 0.4rem; width: 100%; }
      button { margin-top: 1.2rem; padding: 0.7rem 1rem; cursor: pointer; }
      .hint { color: #555; font-size: 0.95rem; }
      code { background: #f3f3f3; padding: 0.1rem 0.3rem; }
    </style>
  </head>
  <body>
    <h1>Factur-X Webservice</h1>
    <p>This browser page uploads a regular PDF and a Factur-X / Order-X XML file, then returns the generated PDF.</p>
    <p class="hint">API docs: <a href="/pdf-a3/apidocs/">/pdf-a3/apidocs/</a></p>
    {% if error_message %}
    <div style="margin-top: 1rem; padding: 0.9rem; border: 1px solid #d33; background: #fff3f3; color: #900; border-radius: 8px;">
      <strong>Error:</strong> {{ error_message }}
    </div>
    {% endif %}
    <form action="/generate_facturx" method="post" enctype="multipart/form-data">
      <label for="pdf">PDF file</label>
      <input id="pdf" name="pdf" type="file" accept=".pdf,application/pdf" required>

      <label for="xml">XML file</label>
      <input id="xml" name="xml" type="file" accept=".xml,text/xml,application/xml" required>

      <label for="attachment1">Attachment 1 (optional)</label>
      <input id="attachment1" name="attachment1" type="file">

      <label for="attachment2">Attachment 2 (optional)</label>
      <input id="attachment2" name="attachment2" type="file">

      <label for="attachment3">Attachment 3 (optional)</label>
      <input id="attachment3" name="attachment3" type="file">

      <button type="submit">Generate Factur-X PDF</button>
    </form>
    <p class="hint">This page sends a browser <code>POST</code> request, which is why it works while opening <code>/generate_facturx</code> directly in the browser shows "Method Not Allowed".</p>
  </body>
</html>
"""

PDFA3_GENERATE_HTML = """
<!doctype html>
<html lang="en">
  <head>
    <meta charset="utf-8">
    <title>PDF/A-3 Generate</title>
    <style>
      body { font-family: Arial, sans-serif; margin: 2rem; max-width: 860px; }
      h1 { margin-bottom: 0.5rem; }
      p { line-height: 1.5; }
      form { margin-top: 1.5rem; padding: 1rem; border: 1px solid #ccc; border-radius: 8px; }
      label { display: block; margin-top: 0.9rem; font-weight: bold; }
      input[type=file], input[type=text] { margin-top: 0.4rem; width: 100%; max-width: 100%; }
      button { margin-top: 1.2rem; padding: 0.7rem 1rem; cursor: pointer; }
      .hint { color: #555; font-size: 0.95rem; }
      code { background: #f3f3f3; padding: 0.1rem 0.3rem; }
      .status { margin-top: 1rem; padding: 0.9rem; border-radius: 8px; display: none; }
      .status.error { border: 1px solid #d33; background: #fff3f3; color: #900; }
      .status.ok { border: 1px solid #2b8a3e; background: #f1fff3; color: #1f6f31; }
    </style>
  </head>
  <body>
    <h1>PDF/A-3 Generate</h1>
    <p>This page calls <code>/pdf-a3/generate</code> with JSON Base64 and a Bearer token.</p>
    <p class="hint">API docs: <a href="/pdf-a3/apidocs/">/pdf-a3/apidocs/</a></p>
    <div id="status" class="status"></div>
    <form id="generate-form">
      <label for="token">Bearer token</label>
      <input id="token" type="text" placeholder="Paste JWT token here" required>

      <label for="pdf">PDF file</label>
      <input id="pdf" type="file" accept=".pdf,application/pdf" required>

      <label for="xml">XML file</label>
      <input id="xml" type="file" accept=".xml,text/xml,application/xml" required>

      <label for="attachment1">Attachment 1 (optional)</label>
      <input id="attachment1" type="file">

      <label for="attachment2">Attachment 2 (optional)</label>
      <input id="attachment2" type="file">

      <label for="attachment3">Attachment 3 (optional)</label>
      <input id="attachment3" type="file">

      <button type="submit">Generate PDF/A-3</button>
    </form>
    <script>
      function showStatus(message, ok) {
        const box = document.getElementById("status");
        box.className = "status " + (ok ? "ok" : "error");
        box.textContent = message;
        box.style.display = "block";
      }

      function fileToBase64(file) {
        return new Promise((resolve, reject) => {
          const reader = new FileReader();
          reader.onload = () => {
            const result = String(reader.result || "");
            const parts = result.split(",");
            resolve(parts.length > 1 ? parts[1] : "");
          };
          reader.onerror = () => reject(new Error("Unable to read file: " + file.name));
          reader.readAsDataURL(file);
        });
      }

      function base64ToBytes(base64) {
        const binary = atob(base64);
        const bytes = new Uint8Array(binary.length);
        for (let i = 0; i < binary.length; i++) bytes[i] = binary.charCodeAt(i);
        return bytes;
      }

      document.getElementById("generate-form").addEventListener("submit", async (event) => {
        event.preventDefault();
        try {
          const token = document.getElementById("token").value.trim();
          const pdfFile = document.getElementById("pdf").files[0];
          const xmlFile = document.getElementById("xml").files[0];
          if (!token || !pdfFile || !xmlFile) {
            throw new Error("Token, PDF file, and XML file are required.");
          }
          const attachments = [];
          for (const id of ["attachment1", "attachment2", "attachment3"]) {
            const file = document.getElementById(id).files[0];
            if (file) {
              attachments.push({
                filename: file.name,
                content: await fileToBase64(file)
              });
            }
          }
          const payload = {
            pdf: { content: await fileToBase64(pdfFile) },
            xml: { content: await fileToBase64(xmlFile) },
            attachments: attachments
          };
          const response = await fetch("/pdf-a3/generate", {
            method: "POST",
            headers: {
              "Content-Type": "application/json",
              "Authorization": "Bearer " + token
            },
            body: JSON.stringify(payload)
          });
          const data = await response.json();
          if (!response.ok) {
            throw new Error(data.error || "Request failed");
          }
          const bytes = base64ToBytes(data.pdfa3.content);
          const blob = new Blob([bytes], { type: "application/pdf" });
          const url = URL.createObjectURL(blob);
          const link = document.createElement("a");
          link.href = url;
          link.download = "generated-pdfa3.pdf";
          link.click();
          URL.revokeObjectURL(url);
          showStatus("PDF/A-3 generated successfully.", true);
        } catch (error) {
          showStatus(error.message, false);
        }
      });
    </script>
  </body>
</html>
"""

PDFA3_EXTRACT_HTML = """
<!doctype html>
<html lang="en">
  <head>
    <meta charset="utf-8">
    <title>PDF/A-3 Extract</title>
    <style>
      body { font-family: Arial, sans-serif; margin: 2rem; max-width: 860px; }
      h1 { margin-bottom: 0.5rem; }
      p { line-height: 1.5; }
      form { margin-top: 1.5rem; padding: 1rem; border: 1px solid #ccc; border-radius: 8px; }
      label { display: block; margin-top: 0.9rem; font-weight: bold; }
      input[type=file], input[type=text] { margin-top: 0.4rem; width: 100%; max-width: 100%; }
      button { margin-top: 1.2rem; padding: 0.7rem 1rem; cursor: pointer; }
      .hint { color: #555; font-size: 0.95rem; }
      code { background: #f3f3f3; padding: 0.1rem 0.3rem; }
      .status { margin-top: 1rem; padding: 0.9rem; border-radius: 8px; display: none; }
      .status.error { border: 1px solid #d33; background: #fff3f3; color: #900; }
      .status.ok { border: 1px solid #2b8a3e; background: #f1fff3; color: #1f6f31; }
    </style>
  </head>
  <body>
    <h1>PDF/A-3 Extract</h1>
    <p>This page calls <code>/pdf-a3/extract</code> with JSON Base64 and a Bearer token.</p>
    <p class="hint">API docs: <a href="/pdf-a3/apidocs/">/pdf-a3/apidocs/</a></p>
    <div id="status" class="status"></div>
    <form id="extract-form">
      <label for="token">Bearer token</label>
      <input id="token" type="text" placeholder="Paste JWT token here" required>

      <label for="pdfa3">PDF/A-3 file</label>
      <input id="pdfa3" type="file" accept=".pdf,application/pdf" required>

      <button type="submit">Extract Embedded Files</button>
    </form>
    <script>
      function showStatus(message, ok) {
        const box = document.getElementById("status");
        box.className = "status " + (ok ? "ok" : "error");
        box.textContent = message;
        box.style.display = "block";
      }

      function fileToBase64(file) {
        return new Promise((resolve, reject) => {
          const reader = new FileReader();
          reader.onload = () => {
            const result = String(reader.result || "");
            const parts = result.split(",");
            resolve(parts.length > 1 ? parts[1] : "");
          };
          reader.onerror = () => reject(new Error("Unable to read file: " + file.name));
          reader.readAsDataURL(file);
        });
      }

      function base64ToBytes(base64) {
        const binary = atob(base64);
        const bytes = new Uint8Array(binary.length);
        for (let i = 0; i < binary.length; i++) bytes[i] = binary.charCodeAt(i);
        return bytes;
      }

      function downloadBase64File(base64, filename, mimeType) {
        if (!base64) return;
        const blob = new Blob([base64ToBytes(base64)], { type: mimeType || "application/octet-stream" });
        const url = URL.createObjectURL(blob);
        const link = document.createElement("a");
        link.href = url;
        link.download = filename || "download.bin";
        link.click();
        URL.revokeObjectURL(url);
      }

      document.getElementById("extract-form").addEventListener("submit", async (event) => {
        event.preventDefault();
        try {
          const token = document.getElementById("token").value.trim();
          const pdfFile = document.getElementById("pdfa3").files[0];
          if (!token || !pdfFile) {
            throw new Error("Token and PDF/A-3 file are required.");
          }
          const payload = {
            pdfa3: { content: await fileToBase64(pdfFile) }
          };
          const response = await fetch("/pdf-a3/extract", {
            method: "POST",
            headers: {
              "Content-Type": "application/json",
              "Authorization": "Bearer " + token
            },
            body: JSON.stringify(payload)
          });
          const data = await response.json();
          if (!response.ok) {
            throw new Error(data.error || "Request failed");
          }
          if (data.xml && data.xml.content) {
            downloadBase64File(data.xml.content, data.xml.filename || "metadata.xml", data.xml.mimeType || "application/xml");
          }
          if (Array.isArray(data.attachments)) {
            for (const item of data.attachments) {
              downloadBase64File(item.content, item.filename, item.mimeType);
            }
          }
          showStatus("Embedded files extracted successfully.", true);
        } catch (error) {
          showStatus(error.message, false);
        }
      });
    </script>
  </body>
</html>
"""


def _error(message, status_code=400):
    return jsonify({"error": message}), status_code


def _decode_b64(value, field_name):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Missing or invalid field '{field_name}.content'")
    try:
        return base64.b64decode(value, validate=True)
    except Exception:
        raise ValueError(f"Invalid base64 content in '{field_name}.content'")


def _encode_b64(raw_bytes):
    return base64.b64encode(raw_bytes).decode("ascii")


def _extract_bearer_token():
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return None
    token = auth[7:].strip()
    return token or None


def _jwks_url():
    return os.getenv("PDFA3_JWKS_URL", "").strip()


def _jwt_issuer():
    return os.getenv("PDFA3_JWT_ISSUER", "").strip()


def _jwt_audience():
    return os.getenv("PDFA3_JWT_AUDIENCE", "").strip()


def _validate_jwt_token(token):
    jwks_url = _jwks_url()
    if not jwks_url:
        raise PermissionError(
            "JWT validation is enabled but PDFA3_JWKS_URL is not configured"
        )
    header = jwt.get_unverified_header(token)
    kid = header.get("kid")
    if not kid:
        raise PermissionError("JWT header does not include 'kid'")
    jwks = requests.get(jwks_url, timeout=8).json()
    keys = jwks.get("keys", [])
    key_dict = next((k for k in keys if k.get("kid") == kid), None)
    if not key_dict:
        raise PermissionError("No matching JWKS key found for token kid")
    public_key = jwt.algorithms.RSAAlgorithm.from_jwk(key_dict)
    options = {
        "verify_signature": True,
        "verify_exp": True,
        "verify_iss": bool(_jwt_issuer()),
        "verify_aud": bool(_jwt_audience()),
    }
    decoded = jwt.decode(
        token,
        public_key,
        algorithms=["RS256"],
        issuer=_jwt_issuer() or None,
        audience=_jwt_audience() or None,
        options=options,
    )
    if not decoded.get("sub"):
        raise PermissionError("JWT missing required 'sub' claim")
    return decoded


def _require_auth():
    token = _extract_bearer_token()
    if not token:
        return _error("Missing or invalid Bearer token", 401)
    try:
        _validate_jwt_token(token)
    except PermissionError as e:
        return _error(str(e), 403)
    except jwt.InvalidTokenError as e:
        return _error(f"Invalid token: {str(e)}", 403)
    except requests.RequestException as e:
        return _error(f"Unable to fetch JWKS: {str(e)}", 403)
    except Exception as e:
        return _error(f"Authentication failed: {str(e)}", 403)
    return None


@app.route("/", methods=["GET"])
def home():
    return render_template_string(UPLOAD_FORM_HTML, error_message=None)


@app.route('/generate_facturx', methods=['GET', 'POST'])
def generate_facturx():
    if request.method == 'GET':
        return render_template_string(UPLOAD_FORM_HTML, error_message=None)
    try:
        if 'pdf' not in request.files or 'xml' not in request.files:
            raise ValueError("Please choose both a PDF file and an XML file.")
        pdf_upload = request.files['pdf']
        xml_upload = request.files['xml']
        if not pdf_upload.filename or not xml_upload.filename:
            raise ValueError("Please choose both a PDF file and an XML file.")

        app.logger.debug('request.files=%s', request.files)
        pdf_bytes = pdf_upload.read()
        xml_byte = xml_upload.read()
        if not pdf_bytes:
            raise ValueError("The selected PDF file is empty.")
        if not xml_byte:
            raise ValueError("The selected XML file is empty.")

        attachments = {}
        for i in range(MAX_ATTACHMENTS):
            attach_key = 'attachment%d' % (i + 1)
            attachment = request.files.get(attach_key)
            if attachment and attachment.filename:
                attachment_bytes = attachment.read()
                if attachment_bytes:
                    attachments[attachment.filename] = {
                        'filedata': attachment_bytes,
                    }

        app.logger.debug('attachments keys=%s', attachments.keys())
        output_pdf_bytes = generate_from_binary(
            pdf_bytes, xml_byte, attachments=attachments)

        download_name = "generated-facturx.pdf"
        if pdf_upload.filename.lower().endswith(".pdf"):
            download_name = pdf_upload.filename[:-4] + "-facturx.pdf"
        app.logger.info(
            'Factur-X or Order-X document successfully returned by webservice')
        return send_file(
            BytesIO(output_pdf_bytes),
            as_attachment=True,
            download_name=download_name,
            mimetype="application/pdf",
        )
    except Exception as e:
        app.logger.exception("Browser upload generation failed")
        return render_template_string(
            UPLOAD_FORM_HTML, error_message=str(e)
        ), 400


@app.route("/pdf-a3/generate", methods=["GET", "POST"])
def pdfa3_generate():
    if request.method == "GET":
        return render_template_string(PDFA3_GENERATE_HTML)
    """
    Generate PDF/A-3 with embedded XML and optional attachments
    ---
    tags:
      - PDF/A-3
    security:
      - Bearer: []
    consumes:
      - application/json
    produces:
      - application/json
    parameters:
      - in: body
        name: body
        required: true
        schema:
          type: object
          properties:
            pdf:
              type: object
              properties:
                content:
                  type: string
            xml:
              type: object
              properties:
                content:
                  type: string
            attachments:
              type: array
              items:
                type: object
                properties:
                  content:
                    type: string
                  filename:
                    type: string
                  mimeType:
                    type: string
            lang:
              type: string
            afrelationship:
              type: string
    responses:
      200:
        description: Generated PDF/A-3 in Base64
      400:
        description: Bad request
      401:
        description: Unauthorized
      403:
        description: Forbidden
    """
    auth_error = _require_auth()
    if auth_error:
        return auth_error
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return _error("Request body must be valid JSON", 400)
    try:
        pdf_payload = payload.get("pdf", {})
        xml_payload = payload.get("xml", {})
        pdf_bytes = _decode_b64(pdf_payload.get("content"), "pdf")
        xml_bytes = _decode_b64(xml_payload.get("content"), "xml")
        attachments_payload = payload.get("attachments", [])
        if attachments_payload is None:
            attachments_payload = []
        if not isinstance(attachments_payload, list):
            raise ValueError("Field 'attachments' must be an array")
        attachments = {}
        for i, item in enumerate(attachments_payload, start=1):
            if not isinstance(item, dict):
                raise ValueError("Each attachment must be an object")
            content = _decode_b64(item.get("content"), f"attachments[{i}]")
            filename = item.get("filename") or f"attachment{i}.bin"
            attachments[filename] = {"filedata": content}
        out_pdf_bytes = generate_from_binary(
            pdf_bytes,
            xml_bytes,
            attachments=attachments,
            lang=payload.get("lang"),
            afrelationship=payload.get("afrelationship", "data"),
        )
        return jsonify(
            {"successful": True, "pdfa3": {"content": _encode_b64(out_pdf_bytes)}}
        )
    except ValueError as e:
        return _error(str(e), 400)
    except Exception as e:
        return _error(str(e), 400)


@app.route("/pdf-a3/extract", methods=["GET", "POST"])
def pdfa3_extract():
    if request.method == "GET":
        return render_template_string(PDFA3_EXTRACT_HTML)
    """
    Extract embedded XML and attachments from a PDF/A-3
    ---
    tags:
      - PDF/A-3
    security:
      - Bearer: []
    consumes:
      - application/json
    produces:
      - application/json
    parameters:
      - in: body
        name: body
        required: true
        schema:
          type: object
          properties:
            pdfa3:
              type: object
              properties:
                content:
                  type: string
    responses:
      200:
        description: Extracted files
      400:
        description: Bad request
      401:
        description: Unauthorized
      403:
        description: Forbidden
    """
    auth_error = _require_auth()
    if auth_error:
        return auth_error
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return _error("Request body must be valid JSON", 400)
    try:
        pdfa3_payload = payload.get("pdfa3", {})
        pdf_bytes = _decode_b64(pdfa3_payload.get("content"), "pdfa3")
        reader = PdfReader(BytesIO(pdf_bytes))
        attachments = []
        xml_entry = None
        for attach in reader.attachment_list:
            filename = attach.name or "attachment.bin"
            content = attach.content or b""
            item = {
                "content": _encode_b64(content),
                "filename": filename,
                "mimeType": "application/octet-stream",
            }
            if filename.lower().endswith(".xml") and xml_entry is None:
                xml_entry = item
            else:
                attachments.append(item)
        if xml_entry is None:
            xml_entry = {"content": "", "filename": "", "mimeType": "application/xml"}
        return jsonify({"successful": True, "attachments": attachments, "xml": xml_entry})
    except ValueError as e:
        return _error(str(e), 400)
    except Exception as e:
        return _error(str(e), 400)


def main(args=None):
    if args is None:
        args = sys.argv[1:]
    usage = "facturx_webservice.py [options]"
    epilog = "Script written by Alexis de Lattre. "\
        "Published under the BSD licence."
    description = "This is a Flask application that exposes a REST "\
        "webservice to generate a Factur-X invoice from a PDF file and an "\
        "XML file."
    parser = argparse.ArgumentParser(
        usage=usage, epilog=epilog, description=description)
    parser.add_argument(
        '-s', '--host', dest='host', default='127.0.0.1',
        help="The hostname to listen on. Defaults to '127.0.0.1': "
             "the webservice will only accept connexions from localhost. Use "
             "'0.0.0.0' to have the webservice available from a remote host (but "
             "it is recommended to listen on localhost and use an HTTPS proxy to "
             "listen to remote connexions).")
    parser.add_argument(
        '-p', '--port', dest='port', type=int, default=5000,
        help="Port on which the webservice listens. You can select "
             "any port between 1024 and 65535. Default port is 5000.")
    parser.add_argument(
        '-d', '--debug', dest='debug', action='store_true',
        help="Enable debug mode.")
    parser.add_argument(
        '-l', '--logfile', dest='logfile',
        help="Logs to a file instead of stdout.")
    parser.add_argument(
        '-n', '--loglevel', dest='loglevel', default='info',
        help="Log level. Possible values: critical, error, warning, "
             "info (default), debug.")
    parser.add_argument(
        '--jwks-url', dest='jwks_url', default=None,
        help="JWKS URL used to validate JWT bearer tokens on /pdf-a3 endpoints.")
    parser.add_argument(
        '--jwt-issuer', dest='jwt_issuer', default=None,
        help="Optional JWT issuer to validate.")
    parser.add_argument(
        '--jwt-audience', dest='jwt_audience', default=None,
        help="Optional JWT audience to validate.")
    args = parser.parse_args()
    if args.jwks_url:
        os.environ['PDFA3_JWKS_URL'] = args.jwks_url
    if args.jwt_issuer:
        os.environ['PDFA3_JWT_ISSUER'] = args.jwt_issuer
    if args.jwt_audience:
        os.environ['PDFA3_JWT_AUDIENCE'] = args.jwt_audience
    if args.logfile:
        formatter = logging.Formatter(
            "[%(asctime)s] %(levelname)s %(message)s")
        handler = RotatingFileHandler(args.logfile)
        if args.loglevel == 'debug':
            level = logging.DEBUG
        elif args.loglevel == 'critical':
            level = logging.CRITICAL
        elif args.loglevel == 'warning':
            level = logging.WARNING
        elif args.loglevel == 'error':
            level = logging.ERROR
        else:
            level = logging.INFO
        handler.setLevel(level)
        handler.setFormatter(formatter)
        fxlogger.setLevel(level)
        fxlogger.addHandler(handler)
        app.logger.addHandler(handler)
        app.logger.info('Start webservice to generate Factur-X invoices')
    fxlogger.info('webservice version %s using factur-x lib version %s', __version__, fxversion)
    app.run(debug=args.debug, port=args.port, host=args.host)


def run():
    if __name__ == '__main__':
        main()


run()
