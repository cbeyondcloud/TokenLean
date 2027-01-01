# Fine-tuning Pipeline — Cloud Run Job for domain-specific fine-tuning
# Pinned by digest; Dependabot proposes the tag's new digest for review.
FROM python:3.11-slim@sha256:460ebf263e489b10d56154d7e3f4380623a3dbbb28c1c71d49a0a9766864801d

WORKDIR /app

# Install dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy pipeline code
COPY pipeline.py .

# Run as non-root
USER 1000

ENTRYPOINT ["python", "pipeline.py"]
