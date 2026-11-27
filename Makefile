.PHONY: setup test dataset eval report ui run walkthrough
setup:        ; pip install -r backend/requirements.txt && cd frontend && npm install
ui:           ; cd frontend && node build.mjs
run: ui       ; cd backend && uvicorn app.main:app --port 8000
demo:         ; python demo/run_demo.py
test:         ; cd backend && python -m pytest tests && cd ../frontend && npm test
dataset:      ; cd backend && python -m eval.generate_dataset --out eval/dataset --n 99 --seed 7 --stress-pages 1000
eval: dataset ; cd backend && python -m eval.run_eval --workers 2 && python -m eval.bench_ocr
report:       ; cd backend && python -m eval.make_report
walkthrough:  ; cd frontend && node test/record_walkthrough.mjs
