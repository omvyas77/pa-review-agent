#!/usr/bin/env bash
# Generate the synthetic patient population with a pinned Synthea release.
#
# Reproducible by design: pinned jar (checked by SHA-256), fixed population seed, fixed clinician
# seed and a fixed reference date. Without the reference date Synthea simulates up to "today",
# so two runs on different days would produce different patients.
set -euo pipefail

SYNTHEA_VERSION="v4.0.0"
SYNTHEA_SHA256="ed43c20ad40ba5c3bc724503a5af032715fe3c491620b766148e7c2361e6ecc1"
SYNTHEA_URL="https://github.com/synthetichealth/synthea/releases/download/${SYNTHEA_VERSION}/synthea-with-dependencies.jar"

SEED="${SEED:-20261120}"
POPULATION="${POPULATION:-300}"
REFERENCE_DATE="${REFERENCE_DATE:-20261101}"
# Adults only: every coverage scenario in this project is for an adult beneficiary.
AGE_RANGE="${AGE_RANGE:-25-85}"
STATE="Massachusetts"

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
BIN_DIR="${ROOT}/data/raw/synthea-bin"
OUT_DIR="${ROOT}/data/raw/synthea"
JAR="${BIN_DIR}/synthea-${SYNTHEA_VERSION}.jar"

command -v java >/dev/null || { echo "Java 17+ is required (Synthea ${SYNTHEA_VERSION})." >&2; exit 1; }

mkdir -p "${BIN_DIR}"
if [[ ! -f "${JAR}" ]]; then
  echo "Downloading Synthea ${SYNTHEA_VERSION} ..."
  curl -sS -L --fail -o "${JAR}.part" "${SYNTHEA_URL}"
  mv "${JAR}.part" "${JAR}"
fi
echo "${SYNTHEA_SHA256}  ${JAR}" | shasum -a 256 -c - >/dev/null \
  || { echo "Checksum mismatch for ${JAR}; delete it and re-run." >&2; exit 1; }

# Start from an empty output folder so files from an earlier run can't linger.
rm -rf "${OUT_DIR}"
mkdir -p "${OUT_DIR}"

ARGS=(
  -s "${SEED}"
  -cs "${SEED}"
  -r "${REFERENCE_DATE}"
  -p "${POPULATION}"
  -a "${AGE_RANGE}"
  "--exporter.baseDirectory=${OUT_DIR}/"
  --exporter.fhir.export=true
  --exporter.fhir.use_us_core_ig=true
  --exporter.fhir.transaction_bundle=true
  --exporter.hospital.fhir.export=false
  --exporter.practitioner.fhir.export=false
  --exporter.metadata.export=false
  --generate.only_alive_patients=true
  "${STATE}"
)

echo "Running Synthea ${SYNTHEA_VERSION}: ${ARGS[*]}"
java -jar "${JAR}" "${ARGS[@]}" > "${OUT_DIR}/synthea.log" 2>&1 \
  || { echo "Synthea failed; see ${OUT_DIR}/synthea.log" >&2; exit 1; }

PATIENT_FILES=$(find "${OUT_DIR}/fhir" -name '*.json' | wc -l | tr -d ' ')
JAVA_VERSION=$(java -version 2>&1 | head -1)

# The manifest records how the data was made. Its timestamp is the only part that changes
# between runs; the Parquet tables built from the bundles do not.
cat > "${ROOT}/data/raw/MANIFEST.json" <<EOF
{
  "generator": "synthea",
  "version": "${SYNTHEA_VERSION}",
  "jar_sha256": "${SYNTHEA_SHA256}",
  "seed": ${SEED},
  "clinician_seed": ${SEED},
  "reference_date": "${REFERENCE_DATE}",
  "population": ${POPULATION},
  "age_range": "${AGE_RANGE}",
  "state": "${STATE}",
  "arguments": "$(printf '%s ' "${ARGS[@]}" | sed "s|${ROOT}/||g; s/ *$//")",
  "java": "${JAVA_VERSION//\"/}",
  "patient_bundles": ${PATIENT_FILES},
  "generated_at": "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
}
EOF
echo "Wrote ${PATIENT_FILES} bundles to ${OUT_DIR}/fhir and data/raw/MANIFEST.json"
