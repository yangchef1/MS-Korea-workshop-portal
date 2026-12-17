# =============================================================================
# Backend-only container image
# =============================================================================
# Frontend is deployed separately via Azure Static Web Apps.

# Pinned by digest for reproducible builds; Dependabot keeps the digest current.
FROM python:3.11-slim-trixie@sha256:7032841967d07aa3353905945dc186901c89b6b319c61425f4439f677a4a8a34

WORKDIR /app

# Install system dependencies (libicu is required by Bicep CLI)
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    libicu-dev \
    && rm -rf /var/lib/apt/lists/*

# Install Bicep standalone CLI for Bicep → ARM template compilation.
# Pinned version with SHA-256 verification (update both values together).
ARG BICEP_VERSION=v0.49.2
ARG BICEP_SHA256=0ab9de90c2493f206f8281bae74f9ee2d5ed3605548dab1adf41fef185e1f7c5
RUN curl -fsSLo /usr/local/bin/bicep \
        https://github.com/Azure/bicep/releases/download/${BICEP_VERSION}/bicep-linux-x64 \
    && echo "${BICEP_SHA256}  /usr/local/bin/bicep" | sha256sum -c - \
    && chmod +x /usr/local/bin/bicep \
    && bicep --version

# Create non-root user for security
RUN useradd --create-home --shell /bin/bash appuser

# Install Python dependencies
COPY backend/requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# Copy backend application
COPY backend/app ./app

# Change ownership to non-root user
RUN chown -R appuser:appuser /app

# Switch to non-root user
USER appuser

# Expose port
EXPOSE 8000

# Health check
HEALTHCHECK --interval=30s --timeout=10s --start-period=5s --retries=3 \
    CMD curl -f http://localhost:8000/health || exit 1

# Run the application
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
