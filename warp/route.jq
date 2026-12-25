# Bind only single-port tagged VLESS inbounds. No name guessing, no catch-all.
def check($ok; $why): if $ok then . else error($why) end;
def tags:
  [.inbounds[] | select(.protocol=="vless") |
    (.port|tostring) as $port | select($ports | index($port)) |
    {port:$port, tag:.tag}] as $chosen |
  check(($chosen|length)==($ports|length) and
        ([$chosen[].port]|unique|length)==($ports|length); "expected one VLESS listener per port") |
  [.inbounds[].tag] as $all |
  [$chosen[].tag | . as $name |
    check(type=="string" and length>0 and ([$all[]|select(.==$name)]|length)==1; "ambiguous tag")];
def patch($names):
  check(($names|length)>0 and (.outbounds|length)>0; "missing routing inputs") |
  check(all(.outbounds[]; .tag!="hermes-warp"); "outbound collision") |
  [.outbounds[]|select(.protocol=="blackhole")|.tag] as $blocked |
  (.routing.rules // []) as $rules |
  check(all($rules[]; .ruleTag!="hermes-warp"); "rule collision") |
  def protected: .outboundTag as $t |
    .ruleTag=="PG_NODE_MALFORMED_DOMAIN_GUARD" or ($t!=null and ($blocked|index($t))!=null);
  .outbounds += [{tag:"hermes-warp",protocol:"socks",settings:{address:"127.0.0.1",port:21819}}] |
  .routing.rules = ([$rules[]|select(protected) |
    .inboundTag = (if ((.inboundTag // [])|length)==0 then $names
                   else [.inboundTag[] | . as $t | select($names|index($t))] end) |
    select(.inboundTag|length>0) | del(.ruleTag)] +
    [{type:"field",ruleTag:"hermes-warp",inboundTag:$names,outboundTag:"hermes-warp"}] +
    $rules);
if $live then patch($existing) else patch(tags) end |
if $legacy then .outbounds[-1].settings |= {servers:[.]} else . end
