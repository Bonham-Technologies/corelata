# syntax=docker/dockerfile:1
# The FIPS test's image (CRL-281, deploy/tests/fips-test.sh): the app image's base, so its own
# Python and Debian's OpenSSL, with OpenSSL's FIPS provider built and turned on as the system's
# default. For the test only: nothing of it ships, and a provider built here is not the
# validated module, whatever version its source is.

FROM python:3.12-slim-bookworm AS provider
RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev make openssl perl
# 3.1.2 because OpenSSL still supports its FIPS provider, under any 3.x library; Debian ships none.
ADD --checksum=sha256:a0ce69b8b97ea6a35b96875235aa453b966ba3cba8af2de23657d8b6767d6539 \
    https://github.com/openssl/openssl/releases/download/openssl-3.1.2/openssl-3.1.2.tar.gz /src/
RUN cd /src && tar -xzf openssl-3.1.2.tar.gz --strip-components=1 \
 && ./Configure enable-fips no-tests >/dev/null \
 && make -s -j"$(nproc)" build_generated >/dev/null \
 && make -s -j"$(nproc)" providers/fips.so >/dev/null \
 && openssl fipsinstall -quiet -module providers/fips.so -out fipsmodule.cnf

FROM python:3.12-slim-bookworm
COPY --from=ghcr.io/astral-sh/uv:0.13.0 /uv /usr/local/bin/uv
# As the app image: Tesseract, and Pango with HarfBuzz's subsetter for the PDF export.
RUN apt-get update \
 && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-eng \
      libpango-1.0-0 libpangoft2-1.0-0 libharfbuzz-subset0 \
 && rm -rf /var/lib/apt/lists/*
COPY --from=provider /src/providers/fips.so /usr/lib/x86_64-linux-gnu/ossl-modules/fips.so
COPY --from=provider /src/fipsmodule.cnf /etc/ssl/fipsmodule.cnf
# The default provider is loaded beside fips and every fetch asks for fips=yes, so OpenSSL refuses
# MD5 but still serves md5(usedforsecurity=False). Without it Python would fall back to its own
# MD5 and the tests could not see one of ours.
COPY <<EOF /etc/ssl/openssl.cnf
config_diagnostics = 1
openssl_conf = openssl_init
.include /etc/ssl/fipsmodule.cnf
[openssl_init]
providers = providers
alg_section = algorithms
[providers]
fips = fips_sect
base = active
default = active
[active]
activate = 1
[algorithms]
default_properties = fips=yes
EOF
RUN useradd --create-home tester
ENV UV_PYTHON_DOWNLOADS=never UV_PYTHON=/usr/local/bin/python3.12 UV_LINK_MODE=copy
USER tester
WORKDIR /home/tester
