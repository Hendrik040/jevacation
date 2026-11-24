import json,sys
from PIL import Image
order=json.load(open('order.json'))
W,H=960,540
for k in range(0,len(order),6):
    grp=order[k:k+6]
    im=Image.new('RGB',(W*2,H*3),'#888')
    for i,s in enumerate(grp):
        t=Image.open(f'shots/{s}.png').convert('RGB').resize((W-8,H-8),Image.LANCZOS)
        im.paste(t,((i%2)*W+4,(i//2)*H+4))
    im.save(f'shots/sheet{k//6}.jpg',quality=85)
