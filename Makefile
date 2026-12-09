RTL_DIR ?= ../XiangShan/build/dcache/rtl
JOBS ?= 2
BUILD_DIR := $(CURDIR)/build
RTL_LIST := $(BUILD_DIR)/rtl.txt

.PHONY: run report func-report build clean FORCE

run:
	pytest -v

func-report:
	pytest -v --toffee-report --dcache-func-only --report-dir=build/funcov --report-dump-json

report:
	DCACHE_GENHTML="$$(command -v genhtml)" PATH="$(CURDIR)/coverage-tools:$$PATH" \
		pytest -v --toffee-report --case-coverage --report-dir=build/funcov --report-dump-json

# Picker 在自己的目录中编译，因此先把 RTL 清单转为绝对路径。
$(RTL_LIST): $(RTL_DIR)/filelist.f FORCE | $(BUILD_DIR)
	cd "$(RTL_DIR)" && sed '/^$$/d' filelist.f | xargs -r -d '\n' realpath -e -- > "$@.tmp"
	mv "$@.tmp" "$@"

FORCE:

$(BUILD_DIR):
	mkdir -p "$@"

build: units $(RTL_LIST)
	# Picker 需要新目录，先在临时目录编译，成功后再替换 Python 包。
	rm -rf "$(BUILD_DIR)/DCacheUT.next"
	cd "$(RTL_DIR)" && picker export DCacheUT.sv --sname DCacheUT \
		--tdir "$(BUILD_DIR)/DCacheUT.next" --fs "$(RTL_LIST)" \
		--lang python --sim verilator --coverage \
		-V "--no-coverage --coverage-line --coverage-branch" -j "$(JOBS)" -w waveform.fst

	test -s "$(BUILD_DIR)/DCacheUT.next/_UT_DCacheUT.so"
	rm -rf "$(BUILD_DIR)/DCacheUT"
	mv "$(BUILD_DIR)/DCacheUT.next" "$(BUILD_DIR)/DCacheUT"

.PHONY: units
units:
	@set -e; for unit in UncacheUT StorePipeOff StorePipeOn Sbuffer LoadNackUT LoadFormatUT DCacheEccUT MissTrack; do \
		JOBS=$(JOBS) ./build_unit.sh "$$unit"; \
	done

clean:
	rm -rf build/
