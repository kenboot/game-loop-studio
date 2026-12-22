"""Orthogonal routing on shared tracks. Each grid segment belongs to a single edge."""
from collections import defaultdict
from heapq import heappop,heappush


def routes(nodes,links,refine=False):
    # Node boxes are (left, top, width, height). Ports are distinct even at a merge.
    incoming=defaultdict(list)
    for source,route,target in links:
        incoming[target,route].append(source)
    terminals={}
    slots={}
    xs,ys=set(),set()
    for x,y,w,h in nodes.values():
        for offset in (12,28,44,60):
            xs.update((x-offset,x+w+offset))
            ys.update((y-offset,y+h+offset))
    for link in links:
        source,route,target=link
        x,y,w,h=nodes[source]
        u,v,width,height=nodes[target]
        group=sorted(incoming[target,route],key=lambda key:(nodes[key][1],nodes[key][0],key),reverse=route=="REWORK")
        fraction=(group.index(source)+1)/(len(group)+1)
        if route=="PASS":
            a=(x+w/2,y+h)
            b=(u+width*fraction,v)
            start=(a[0],a[1]+12)
            end=(b[0],b[1]-12)
        else:
            a=(x+w,y+h-20)
            b=(u+width,v+8+fraction*(height-38))
            start=(a[0]+12,a[1])
            end=(b[0]+12,b[1])
        terminals[link]=(a,start,end,b)
        slots[link]=b
        xs.update((start[0],end[0]))
        ys.update((start[1],end[1]))
    if not links:
        return {},{}
    # Outer tracks keep long back-edges and self-loops routable even in dense custom flows.
    for points in (xs,ys):
        low,high=min(points),max(points)
        for i in range(1,len(links)+1):
            points.update((low-14*i,high+14*i))
    xs,ys=sorted(xs),sorted(ys)
    if refine:
        # Add parallel tracks between existing coordinates where many links converge.
        xs=sorted(set(xs)|{(a+b)/2 for a,b in zip(xs,xs[1:]) if b-a>=12})
        ys=sorted(set(ys)|{(a+b)/2 for a,b in zip(ys,ys[1:]) if b-a>=12})
    boxes=[(x-10,y-10,x+w+10,y+h+10) for x,y,w,h in nodes.values()]
    grid={}
    for i,x in enumerate(xs):
        for j,y in enumerate(ys):
            if not any(left<x<right and top<y<bottom for left,top,right,bottom in boxes):
                grid[i,j]=(x,y)
    neighbor=defaultdict(list)
    for key,(x,y) in grid.items():
        i,j=key
        for other,direction in (((i+1,j),1),((i,j+1),2)):
            if other not in grid:
                continue
            u,v=grid[other]
            if any((left<u and x<right and top<y<bottom) if direction==1 else
                   (top<v and y<bottom and left<x<right) for left,top,right,bottom in boxes):
                continue
            length=u-x+v-y
            neighbor[key].append((other,direction,length))
            neighbor[other].append((key,direction,length))
    used=set()
    occupied=set()
    result={}
    # Short, direct delivery paths get first choice. Longer paths use distinct return lanes.
    for link in sorted(links,key=lambda k:(k[1]!="PASS",abs(nodes[k[0]][1]-nodes[k[2]][1]))):
        a,start,end,b=terminals[link]
        first=(xs.index(start[0]),ys.index(start[1]))
        last=(xs.index(end[0]),ys.index(end[1]))
        origin=(first,1 if link[1]=="REWORK" else 2)
        costs={origin:0}
        parents={}
        todo=[(0,0,origin)]
        path=None
        while todo:
            _,cost,state=heappop(todo)
            key,previous=state
            if cost!=costs[state]:
                continue
            if key==last:
                path=[key]
                while state!=origin:
                    state=parents[state]
                    path.append(state[0])
                path.reverse()
                break
            for other,direction,length in neighbor[key]:
                edge=(min(key,other),max(key,other))
                if edge in used:
                    continue
                value=cost+length+(30 if previous!=direction else 0)+(240 if other in occupied else 0)
                dest=(other,direction)
                if value>=costs.get(dest,float("inf")):
                    continue
                parents[dest],costs[dest]=state,value
                px,py=grid[other]
                heappush(todo,(value+abs(px-end[0])+abs(py-end[1]),value,dest))
        if path is None:
            # The editor identifies conflicting placements and offers automatic layout.
            continue
        used.update((min(p,q),max(p,q)) for p,q in zip(path,path[1:]))
        occupied.update(path)
        points=[]
        for pt in [a]+[grid[k] for k in path]+[b]:
            if len(points)>=2:
                p,q=points[-2:]
                if p[0]==q[0]==pt[0] or p[1]==q[1]==pt[1]:
                    points.pop()
            points.append(pt)
        result[link]=points
    if len(result)<len(links) and not refine:
        return routes(nodes,links,True)
    return result,slots
