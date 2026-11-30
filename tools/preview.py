import json,os
root='deck/project'
order=json.load(open('order.json'))
css=open(root+'/deck.css').read()
m={'/_blob/24acbfb62050a8124d27e4433d57a2e9':'deck/assets/sky-wash.jpg','/_blob/9f2471d23ebdb825eac726824566f1b9':'deck/assets/dither-blob.png','/_blob/238ce26d548ec39bafcd420feff6aa76':'deck/assets/dither-ramp.png','/_blob/b6bc01b8344d2898fe9449bfc138c20d':'deck/assets/portrait-hendrik-talk.png'}
body=''
for s in order:
    h=open(f'{root}/slides/{s}.html').read()
    for k,v in m.items(): h=h.replace(k,v)
    body+=h
open('preview.html','w').write(f'''<!doctype html><meta charset=utf-8>
<link rel=stylesheet href="https://fonts.googleapis.com/css2?family=Inter+Tight:wght@400;500;600&family=Inter:wght@400;500&family=Fragment+Mono&family=VT323&display=swap">
<style>*{{margin:0;box-sizing:border-box}}section{{width:1920px;height:1080px;position:relative;overflow:hidden}}aside{{display:none}}.in{{animation:none!important}}
{css}</style>{body}''')
