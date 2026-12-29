# MEDAGENT-X

## Introduction

MEDAGENT-X is a research framework for reproducible, multi-label chest X-ray analysis. It creates a patient-disjoint CheXpert Plus cohort, rejects unusable DICOM views, fine-tunes RAD-DINO for study-level disease classification, retrieves visually similar training studies, and combines vision predictions with report-derived evidence through deterministic label fusion. The framework also includes offline evaluation and optional LLM-based review and evidence-verification experiments.

The maintained implementation is in [`v2/src/medagentx`](v2/src/medagentx). Generated cohorts, model checkpoints, retrieval indexes, and evaluation outputs are written under `v2/artifacts/` by default and are intentionally excluded from version control.

MEDAGENT-X is intended only for research and retrospective evaluation. It is not a medical device and must not be used for diagnosis or clinical decision-making.

## Datasets

### CheXpert Plus

The primary dataset is **CheXpert Plus v1.0**, accessed through Redivis using the locked dataset identifier `aimi.chexpert_plus:5yyj:v1_0`. The pipeline uses:

- image and report metadata from `df_chexpert_plus_240401`;
- training DICOM files from the `dicom_train` file index;
- CheXpert-style labels from `findings_fixed.json` in the `chexpert_labels` file index; and
- report text for retrieval and evidence-based reasoning.

The Redivis training portion is used to construct an internal patient-disjoint train/validation/test cohort. Patients are deterministically assigned 70%/15%/15% using seed 42, preventing a patient from appearing in more than one split. Retrieval is restricted to training studies.

### CheXpert expert-labeled evaluation cohorts

The repository also contains evaluation utilities for the official CheXpert validation and test cohorts: 200 validation studies and 500 test studies with expert labels for Atelectasis, Cardiomegaly, Consolidation, Edema, and Pleural Effusion. These cohorts are used only for separate external evaluation and are not added to the training or retrieval corpus.

Dataset files are not distributed with this repository. Users must obtain the required access, accept the applicable data-use terms, and follow all privacy and citation requirements.

## How the framework works

1. **Cohort construction:** query CheXpert Plus through Redivis, select a label-enriched patient cohort, and download the required DICOMs and reports.
2. **Quality control and splitting:** reject invalid or unusable views, aggregate CheXpert labels at study level, and create deterministic patient-level splits.
3. **Vision model:** fine-tune RAD-DINO with masked multi-label supervision and select the checkpoint using validation performance.
4. **Retrieval:** embed training studies with the fine-tuned model and store their report-backed representations in a Chroma index.
5. **Fusion and review:** retrieve similar training studies and apply conservative gray-zone label-fusion rules; optional LLM workflows can review or verify evidence.
6. **Evaluation:** tune thresholds on validation data and report vision-only and fused results on held-out test data using the offline Judge metrics.

## Setup

### Execution environment used in this project

The reported experiments were run on the **National Research Platform (NRP)** Kubernetes cluster. We used Linux/AMD64 CUDA 12.1 containers, NRP GPU nodes, and persistent Kubernetes volumes for datasets and experiment outputs. The retained manifests in [`k8s/`](k8s/) provide storage, setup, smoke-test, cohort, and training templates.

The full workflow can also run on another Linux system or cluster with equivalent storage and a CUDA-capable GPU. Cohort preparation and quality control can run on CPU, but RAD-DINO training, embedding, and full evaluation are substantially faster on GPU.

### Python environment

Use Python 3.10 or later. From the repository root:

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
export PYTHONPATH="$PWD/v2/src${PYTHONPATH:+:$PYTHONPATH}"
```

For an NRP or other CUDA 12.1 environment, use the CUDA-pinned dependencies:

```bash
python -m pip install -r requirements-nrp.txt
export PYTHONPATH="$PWD/v2/src${PYTHONPATH:+:$PYTHONPATH}"
```

### NRP container and storage

NRP GPU jobs require a Linux/AMD64 image. When building on Apple Silicon, explicitly select that platform:

```bash
docker build --platform=linux/amd64 \
  -f Dockerfile.nrp \
  -t <registry>/<repository>:<immutable-tag> .
docker push <registry>/<repository>:<immutable-tag>
```

Update the image reference in the Kubernetes manifest you intend to run. In an NRP namespace with the required registry pull secret, create the persistent volumes and verify GPU access:

```bash
kubectl apply -n <namespace> -f k8s/01-storage.yaml
kubectl apply -n <namespace> -f k8s/03-gpu-smoke-test.yaml
kubectl logs -n <namespace> -f job/medagentx-gpu-smoke
```

The supplied storage template creates the `medagentx-data` and `medagentx-runs` claims. Adjust storage classes and capacities for a different cluster before applying it.

### Dataset authentication

Create a Redivis API token with access to the locked CheXpert Plus dataset and expose it only at runtime:

```bash
export REDIVIS_API_TOKEN='<your-token>'
```

Do not commit tokens or place them directly in Kubernetes manifests. Optional LLM workflows additionally require a reachable Ollama server or the documented local MedGemma backend and model weights.

## Reproducing the primary pipeline

Run all commands from the repository root with the virtual environment active and `PYTHONPATH` set as shown above. Unless overridden, the canonical cohort root is `v2/artifacts/cohort_balanced_v1`.

1. Build the label-enriched cohort. This queries Redivis, selects whole patients, downloads reports and DICOMs, and writes selection audits.

   ```bash
   python -m medagentx.cli.build_balanced_cohort
   ```

2. Run the DICOM quality gate. The explicit cohort path is required because this command also supports the older unbalanced cohort layout.

   ```bash
   python -m medagentx.cli.run_quality_gate \
     --cohort-root v2/artifacts/cohort_balanced_v1
   ```

3. Finalize the quality-passed study labels and deterministic patient splits.

   ```bash
   python -m medagentx.cli.finalize_balanced_cohort
   ```

4. Fine-tune RAD-DINO. The selected checkpoint is written to `vision/raddino_finetuned_v1/best_checkpoint.pt` below the cohort root.

   ```bash
   python -m medagentx.cli.train_raddino \
     --cohort-root v2/artifacts/cohort_balanced_v1 \
     --device cuda
   ```

5. Build the train-only Chroma retrieval index.

   ```bash
   python -m medagentx.cli.build_retrieval_index --device cuda
   ```

6. Run validation-set vision and deterministic-fusion evaluation.

   ```bash
   python -m medagentx.cli.run_fusion_eval \
     --split val \
     --device cuda
   ```

7. Tune constrained per-label thresholds using validation predictions only.

   ```bash
   python -m medagentx.cli.tune_vision_thresholds --split val
   ```

8. Optionally generate a standalone vision-only test baseline with the frozen validation policy.

   ```bash
   python -m medagentx.cli.predict_raddino \
     --cohort-root v2/artifacts/cohort_balanced_v1 \
     --split test \
     --device cuda \
     --threshold-policy-json \
       v2/artifacts/cohort_balanced_v1/reasoning/fusion_eval_v1/val/threshold_tuning/threshold_policy_v2.json
   ```

9. Run the final held-out fusion evaluation using the same frozen threshold policy.

   ```bash
   python -m medagentx.cli.run_fusion_eval \
     --split test \
     --device cuda \
     --threshold-policy-json \
       v2/artifacts/cohort_balanced_v1/reasoning/fusion_eval_v1/val/threshold_tuning/threshold_policy_v2.json
   ```

Do not use the test split to select checkpoints, thresholds, fusion rules, or hyperparameters. The training-only retrieval restriction and validation-only tuning are part of the reproduction protocol.

For a quick development smoke test, use the relevant `--max-studies`, `--max-train-studies`, or `--max-val-studies` options shown by each command's `--help`. Limited runs verify execution but do not reproduce the reported evaluation.

Run the automated tests with:

```bash
PYTHONPATH=v2/src pytest v2/tests
```

## Repository layout and data handling

```text
v2/
  src/medagentx/       # Data, vision, retrieval, reasoning, evaluation, and CLI packages
  tests/               # Unit, integration, and contract tests
  scripts/             # Experiment, audit, and documentation helpers
  artifacts/           # Generated data, models, indexes, and evaluations (not committed)
k8s/                   # NRP Kubernetes storage, setup, smoke-test, and job templates
```

Do not commit DICOMs, datasets, access tokens, private metadata, checkpoints, vector databases, or generated cohort artifacts. Store them under `v2/artifacts/`, the NRP persistent volumes, or another approved secure location.

## Acknowledgements

MEDAGENT-X builds on CheXpert Plus, CheXpert, RAD-DINO, PyTorch, Hugging Face Transformers, Chroma, LangGraph, Ollama, Redivis, and the National Research Platform. Cite the applicable datasets, models, software, and infrastructure in publications derived from this repository.
