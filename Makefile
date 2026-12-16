PYTHON ?= python
OUT ?= outputs

.PHONY: run eval validate clean

run:
	$(PYTHON) run_pipeline.py --out $(OUT)

eval:
	$(PYTHON) run_pipeline.py --eval --out $(OUT)

validate:
	$(PYTHON) validate.py --out $(OUT)

clean:
	$(PYTHON) -c "import shutil; shutil.rmtree('$(OUT)', ignore_errors=True)"
