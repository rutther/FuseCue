// Compare visible port centres in screen pixels so zoom never changes the feel.
export function snapCard(node, raw, nodes, zoom, previous={}) {
  const center={x:raw.x+node.data.width/2,y:raw.y+node.data.height/2};
  const matches={};
  for (const axis of ['x','y']) {
    const other=axis==='x' ? 'y' : 'x';
    let best;
    for (const peer of nodes) {
      if (peer.id===node.id || peer.type!=='routingNode' || (axis==='x' && peer.data.kind!==node.data.kind)) continue;
      const point={x:peer.position.x+peer.data.width/2,y:peer.position.y+peer.data.height/2};
      const distance=Math.abs(point[axis]-center[axis])*zoom;
      const held=peer.id===previous[axis]?.id;
      if (distance>(held ? 12 : 8)) continue;
      const along=Math.abs(point[other]-center[other]);
      if (held || !best || distance<best.distance || (distance===best.distance && along<best.along)) {
        best={id:peer.id,point,distance,along,width:peer.data.width,height:peer.data.height};
        if (held) break;
      }
    }
    if (best) matches[axis]=best;
  }
  const x=matches.x?.point.x ?? center.x, y=matches.y?.point.y ?? center.y;
  return {position:{x:x-node.data.width/2,y:y-node.data.height/2},matches,center:{x,y},width:node.data.width,height:node.data.height};
}
