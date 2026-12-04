run:
	pytest -v

report:
	pytest -v test_dcache.py --toffee-report --report-dir=build/funcov --report-dump-json

.PHONY:
	run report 