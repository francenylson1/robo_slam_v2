# Analise 08/12/2026: pose do robo 1 so pelos 3 totens, deixando um ponto de fora (docs/paginas/tres_totens_0812.html)
import sys, json, math, glob, numpy as np
sys.path.insert(0, "C:/Users/User/Desktop/robo_slam_v2/scripts")

import falso_refletor as fr
from centro_totens import fit
D="C:/Users/User/Desktop/robo_slam_v2/data/bancada_fita/robo1/"
# rotulo: (marca gx,gy, F?, {totem: angulo aproximado})
S={"P_1-1_G":((1,1),False,{"A":64,"C":349,"B":46}),
   "P_3-4_F":((3,4),True,{"A":45,"C":275}),
   "P_6-2_F":((6,2),True,{"A":76,"C":235,"B":352}),
   "P_8-3_F":((8,3),True,{"A":118,"C":212}),
   "P_8-3_G":((8,3),False,{"B":49,"A":171,"C":263}),
   "P_10-3_F":((10,3),True,{"A":138,"C":201}),
   "P_10-3_G":((10,3),False,{"B":40,"A":186,"C":248})}
FR=0.44
obs={}
for rot,(g,isF,tt) in S.items():
    arq=glob.glob(D+f"*_{rot}.jsonl")[0]
    V=[json.loads(l.strip().strip(chr(0))) for l in open(arq,encoding="utf-8",errors="ignore") if l.strip()]
    acc={k:{"f":[],"c":[],"d":[]} for k in tt}
    for v in V:
        for m in fr.manchas(v):
            if not fr.aceita(m): continue
            for k,a in tt.items():
                if abs(((m["ang"]-a+180)%360)-180)<6:
                    acc[k]["f"].append(m["c"]); acc[k]["c"].append(fit(m["xy"])[:2]); acc[k]["d"].append(m["d"])
    obs[rot]={k:{"f":np.median(x["f"],axis=0),"c":np.median(x["c"],axis=0),"d":np.median(x["d"])} for k,x in acc.items() if x["f"]}
def pose_F(g): return np.array([g[0]-FR,g[1]]),0.0
def to_world(p,th,loc): c,s=math.cos(th),math.sin(th); return p+np.array([c*loc[0]-s*loc[1],s*loc[0]+c*loc[1]])
def procrustes(L,W):
    L=np.array(L);W=np.array(W);ml,mw=L.mean(0),W.mean(0)
    H=(L-ml).T@(W-mw);th=math.atan2(H[0,1]-H[1,0],H[0,0]+H[1,1])
    c,s=math.cos(th),math.sin(th);R=np.array([[c,-s],[s,c]]);t=mw-R@ml
    res=np.sqrt(np.mean(np.sum((L@R.T+t-W)**2,1)));return t,th,res
for ref in ("f","c"):
    print("=== ponto de referência:", "meio da face" if ref=="f" else "centro ajustado")
    for rot,(g,isF,tt) in S.items():
        # mapa sem este ponto (deixa um de fora), só F e totem <=8 m
        M={}
        for r2,(g2,F2,_) in S.items():
            if r2==rot or not F2: continue
            p,th=pose_F(g2)
            for k,o in obs[r2].items():
                if o["d"]<=8: M.setdefault(k,[]).append(to_world(p,th,o[ref]))
        M={k:np.mean(v,0) for k,v in M.items()}
        ks=[k for k in obs[rot] if k in M and obs[rot][k]["d"]<=8]
        if len(ks)<2: print(rot,"menos de 2 totens"); continue
        t,th,res=procrustes([obs[rot][k][ref] for k in ks],[M[k] for k in ks])
        frente=t+FR*np.array([math.cos(th),math.sin(th)])
        err=np.hypot(*(frente-np.array(g)))
        print(f"{rot:9s} totens {''.join(sorted(ks))}  frente estimada ({frente[0]:.2f},{frente[1]:.2f})  marca {g}  erro {100*err:4.0f} cm  rumo {math.degrees(th):6.1f}°  resíduo {100*res:3.0f} cm")
    # espalhamento do mapa
    for k in "ABC":
        P=[to_world(*pose_F(S[r][0]),obs[r][k][ref]) for r in S if S[r][1] and k in obs[r] and obs[r][k]["d"]<=8]
        if P: P=np.array(P); print(f"  totem {k}: {len(P)} vistas, posição média ({P[:,0].mean():.2f},{P[:,1].mean():.2f}) espalhamento máx {100*np.max(np.hypot(*(P-P.mean(0)).T)):.0f} cm")
