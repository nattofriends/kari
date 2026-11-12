PYTHON ?= python3

venv:
	$(PYTHON) -m venv venv
	venv/bin/pip install -r requirements.txt

test:
	venv/bin/python -m unittest discover -s tests

upgrade-requirements: venv
	venv/bin/pip install pip-tools
	venv/bin/pip-compile -qU --allow-unsafe requirements-minimal.in -o requirements.txt

install-service:
	mkdir -p ~/.config/systemd/user
	ln -sf $(CURDIR)/kari.service ~/.config/systemd/user/

clean:
	rm -rf venv
	find . -type f -name '*.py[co]' -delete -o -type d -name __pycache__ -delete
