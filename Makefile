BUILDDIR=build
DUTILS=dovecot_utils
DUTILS_BUILD=$(DUTILS)/build

all: clean build_dovecot_utils build

.PHONY: clean test ext

clean:
	rm -rf $(BUILDDIR)/
	rm -rf $(DUTILS_BUILD)/
	
build_dovecot_utils:
	mkdir -p $(DUTILS_BUILD)/
	cd $(DUTILS_BUILD) && cmake ../ && make
	
build:
	python3 setup.py build_ext -i -f -j 4

dist: clean build_dovecot_utils
	python3 setup.py bdist_wheel

# cython tokenizer only (does not need the dovecot utils library)
ext:
	python3 setup_parser.py build_ext -i -f

# python3 -m pip install pytest ; run with PYMAILLIB_PURE_PYTHON=1 to test the
# pure python tokenizer
test:
	python3 -m pytest tests
