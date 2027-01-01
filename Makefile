# PortLess developer shortcuts.

.PHONY: install dev up down gateway deals trade-min match-engine sourcing negotiator \
        dealmaker shield-link docugen escrow-guard hitl-approval exception-resolver \
        email-gateway email-processor qc-sandbox escrow-sandbox carrier-sandbox insurance-sandbox

install:
	pip install -r requirements.txt

# --- Combined monolith (all services on port 8081 — recommended for local dev) ---
dev:
	uvicorn app:app --reload --port 8081

up:
	docker compose up --build

down:
	docker compose down

# --- Run an individual service (microservice mode) ---
gateway:
	uvicorn services.api_gateway.main:app --reload --port 8000

deals:
	uvicorn services.deals.main:app --reload --port 8001

trade-min:
	uvicorn services.trade_min.main:app --reload --port 8002

match-engine:
	uvicorn services.match_engine.main:app --reload --port 8003

sourcing:
	uvicorn services.sourcing.main:app --reload --port 8004

negotiation-agent:
	uvicorn agents.negotiation_agent.main:app --reload --port 8005

dealmaker:
	uvicorn services.dealmaker.main:app --reload --port 8006

shield-link:
	uvicorn services.shield_link.main:app --reload --port 8007

docugen:
	uvicorn services.docugen.main:app --reload --port 8008

escrow-guard:
	uvicorn services.escrow_guard.main:app --reload --port 8009

hitl-approval:
	uvicorn services.hitl_approval.main:app --reload --port 8010

exception-resolver:
	uvicorn services.exception_resolver.main:app --reload --port 8011

email-gateway:
	uvicorn services.email_gateway.main:app --reload --port 8012

email-processor:
	uvicorn services.email_processor.main:app --reload --port 8013

# QIMA API contract + SGS / BV portal simulator (tests and demos only; QC_SANDBOX_URL=http://localhost:8014)
qc-sandbox:
	uvicorn services.qc_sandbox.main:app --reload --port 8014

# Tazapay API v3 + Escrow.com API simulator (tests and demos only; ESCROW_SANDBOX_URL=http://localhost:8015)
escrow-sandbox:
	uvicorn services.escrow_sandbox.main:app --reload --port 8015

# Maersk Ocean Booking / Track & Trace / eBL / VGM simulator (tests and demos only; CARRIER_SANDBOX_URL=http://localhost:8016)
carrier-sandbox:
	uvicorn services.carrier_sandbox.main:app --reload --port 8016

# Redkik cargo insurance simulator (tests and demos only; INSURANCE_SANDBOX_URL=http://localhost:8017)
insurance-sandbox:
	uvicorn services.insurance_sandbox.main:app --reload --port 8017
