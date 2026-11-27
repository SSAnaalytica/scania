import re

with open('public/landing.html', 'r', encoding='utf-8', errors='ignore') as f:
    html = f.read()

idx = html.find('Toma de Muestra')
while idx != -1:
    print('--- Match ---')
    print(html[max(0, idx-100) : min(len(html), idx+300)])
    idx = html.find('Toma de Muestra', idx + 1)
