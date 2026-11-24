#!/bin/bash
# Build all three front-ends and the SN Computer Science single-file bundle inside a
# throwaway TeX Live container, and report errors, undefined references and arXiv IDs.
#
#   docker run --rm -v "$PWD":/w texlive/texlive:latest-small bash /w/tools/texall_docker.sh
for m in https://mirrors.mit.edu/CTAN/systems/texlive/tlnet https://mirror.ctan.org/systems/texlive/tlnet; do
  tlmgr option repository "$m" >/dev/null 2>&1
  tlmgr install collection-fontsrecommended collection-latexrecommended collection-latexextra \
    newtx fontaxes xstring txfonts kastrup sttools ieeetran >/tmp/tl.log 2>&1 && { echo "packages from $m"; break; }
  echo "mirror failed: $m"; tail -2 /tmp/tl.log
done
(apt-get -qq update && apt-get -qq install -y poppler-utils python3) >/dev/null 2>&1
build() {
  cd "$1" || return
  rm -f main.aux main.bbl main.blg main.log main.out
  pdflatex -interaction=nonstopmode main.tex >/dev/null 2>&1
  bibtex main >/tmp/bib.log 2>&1
  pdflatex -interaction=nonstopmode main.tex >/dev/null 2>&1
  pdflatex -interaction=nonstopmode main.tex >/dev/null 2>&1
  echo "== $1: $(pdfinfo main.pdf 2>/dev/null | grep Pages)"
  echo "   errors: $(grep -c '^! ' main.log)  undefined: $(grep -c -E '(Reference|Citation) .* undefined' main.log)  bibtex warnings: $(grep -c -i warning /tmp/bib.log)"
  grep -n '^! ' main.log | head -3
  grep -E '(Reference|Citation) .* undefined' main.log | head -3
  echo "   arXiv ids with dot: $(pdftotext main.pdf - | grep -c -E 'arXiv:[0-9]{4}\.[0-9]{4,5}')  without: $(pdftotext main.pdf - | grep -c -E 'arXiv:[0-9]{8,9}\b')"
  echo "   '??' count: $(pdftotext main.pdf - | grep -c '??')"
}
build /w/paper/sncs
build /w/paper/emse
build /w/paper
cd /w && python3 tools/make_single_tex.py --build sncs --out /tmp/sncs-single | tail -2 \
  && rm -rf /w/dist/sncs-single && mkdir -p /w/dist && cp -r /tmp/sncs-single /w/dist/
chown -R "$(stat -c %u:%g /w/README.md)" /w/paper /w/dist
