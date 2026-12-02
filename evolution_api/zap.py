#!/usr/bin/env python3
"""
Script de teste manual do envio de WhatsApp pela Evolution API.

Toda a configuração (URL, instância, chave de API e número de destino) vem
do .env da raiz do projeto — nada de credencial no código.

Uso:
    python evolution_api/zap.py                 # envia para WHATSAPP_NUMBER_ALERTA
    python evolution_api/zap.py <numero>   # envia para outro número
"""
import os
import sys
import json

import requests
from dotenv import load_dotenv

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
load_dotenv(os.path.join(BASE_DIR, ".env"))

base_url = os.getenv("EVOLUTION_BASE_URL")
instance_name = os.getenv("EVOLUTION_INSTANCE")
api_key = os.getenv("EVOLUTION_API_KEY")
numero_destino = sys.argv[1] if len(sys.argv) > 1 else os.getenv("WHATSAPP_NUMBER_ALERTA")

faltando = [
    nome
    for nome, valor in (
        ("EVOLUTION_BASE_URL", base_url),
        ("EVOLUTION_INSTANCE", instance_name),
        ("EVOLUTION_API_KEY", api_key),
        ("WHATSAPP_NUMBER_ALERTA", numero_destino),
    )
    if not valor
]
if faltando:
    print(f"Variáveis ausentes no .env: {', '.join(faltando)}")
    sys.exit(1)

url = f"{base_url}/message/sendText/{instance_name}"

headers = {
    "apikey": api_key,
    "Content-Type": "application/json",
}

payload = {
    "number": numero_destino,
    "text": (
        "TESTE AUTOMÁTICO - Evolution API\n\n"
        f"Instance: {instance_name}\n"
        "Status: OK"
    ),
    "options": {
        "delay": 1200,
        "presence": "composing",
        "linkPreview": False,
    },
}

print(f"Enviando mensagem de teste para {numero_destino} via {instance_name}...")

try:
    response = requests.post(url, headers=headers, json=payload, timeout=30)
    print(f"Status Code: {response.status_code}")

    if response.status_code in (200, 201, 202):
        print("Mensagem enviada com sucesso.")
        print(json.dumps(response.json(), indent=2, ensure_ascii=False))
    else:
        print(f"Erro HTTP {response.status_code}")
        print(response.text)
except Exception as e:
    print(f"Erro: {e}")
