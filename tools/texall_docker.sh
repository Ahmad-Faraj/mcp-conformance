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

# Scientific Reports: main and supplementary cross-reference each other (xr-hyper),
# so they are compiled in turn until both resolve.
cd /w/paper/srep && rm -f main.aux supplementary.aux *.bbl *.blg *.log *.out
for doc in main supplementary; do pdflatex -interaction=nonstopmode $doc.tex >/dev/null 2>&1; bibtex $doc >/dev/null 2>&1; done
for pass in 1 2; do for doc in main supplementary; do pdflatex -interaction=nonstopmode $doc.tex >/dev/null 2>&1; done; done
for doc in main supplementary; do
  echo "== /w/paper/srep/$doc: $(pdfinfo $doc.pdf 2>/dev/null | grep Pages)"
  echo "   errors: $(grep -c '^! ' $doc.log)  undefined: $(grep -c -E '(Reference|Citation) .* undefined' $doc.log)"
  grep -n '^! ' $doc.log | head -3
  grep -E '(Reference|Citation) .* undefined' $doc.log | head -5
  echo "   '??' count: $(pdftotext $doc.pdf - | grep -c '??')"
done
cd /w && python3 tools/make_single_tex.py --build sncs --out /tmp/sncs-single | tail -2 \
  && rm -rf /w/dist/sncs-single && mkdir -p /w/dist && cp -r /tmp/sncs-single /w/dist/
chown -R "$(stat -c %u:%g /w/README.md)" /w/paper /w/dist
