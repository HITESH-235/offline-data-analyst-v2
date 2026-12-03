"""Local Qwen2 prompt preflight using the installed model's own BPE metadata.

No inference and no provider options are changed. Unknown tokenizers/templates
fail explicitly rather than sending a silently truncated planner contract.
"""
import functools
import json
import re
import unicodedata
import urllib.request
from app.services.request_control import current_request

class PromptBudgetError(ValueError):
    pass

def _metadata(base, path, payload=None):
    control=current_request.get()
    timeout=min(5,control.remaining()) if control else 5
    request=urllib.request.Request(base.rstrip('/')+path,
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={'Content-Type':'application/json'})
    with urllib.request.urlopen(request,timeout=timeout) as response:
        value=json.load(response)
    if control:control.check()
    return value

@functools.lru_cache(maxsize=4)
def _tokenizer(base, model):
    data=_metadata(base,'/api/show',{'model':model,'verbose':True})
    info=data.get('model_info',{})
    template=data.get('template','')
    if (info.get('tokenizer.ggml.model')!='gpt2' or info.get('tokenizer.ggml.pre')!='qwen2'
        or '<|im_start|>system' not in template or '<|im_start|>user' not in template
        or info.get('tokenizer.ggml.add_bos_token') is not False):
        raise PromptBudgetError('Local planner input budget cannot be verified for this tokenizer/template; no planning call sent.')
    # GPT-2 reversible byte alphabet, shared by this installed Qwen2 tokenizer.
    values=list(range(33,127))+list(range(161,173))+list(range(174,256))
    chars=values[:];extra=0
    for byte in range(256):
        if byte not in values:values.append(byte);chars.append(256+extra);extra+=1
    alphabet=dict(zip(values,map(chr,chars)))
    ranks={tuple(pair.split(' ')):i for i,pair in enumerate(info['tokenizer.ggml.merges'])}
    return alphabet,ranks

def content_tokens(text, alphabet, ranks):
    # Build Unicode property classes from the actual input: equivalent to the
    # Qwen2 L/N pretokenizer without adding a regex/tokenizer dependency.
    letters=''.join(sorted({c for c in text if unicodedata.category(c).startswith('L')}))
    numbers=''.join(sorted({c for c in text if unicodedata.category(c).startswith('N')}))
    L='['+re.escape(letters)+']' if letters else r'[^\s\S]'
    N='['+re.escape(numbers)+']' if numbers else r'[^\s\S]'
    non='['+re.escape(letters+numbers)+']' if letters+numbers else r'[^\s\S]'
    # The alternatives and order are those of tokenizer.ggml.pre=qwen2.
    pattern=(r"(?i:'s|'t|'re|'ve|'m|'ll|'d)|(?:(?![\r\n]|"+non+r").)?"+L+r"+|"+N+
             r"| ?(?:(?!\s|"+non+r").)+[\r\n]*|\s*[\r\n]+|\s+(?!\S)|\s+")
    pieces=re.findall(pattern,text)
    if ''.join(pieces)!=text:raise PromptBudgetError('Local planner tokenizer could not cover the input; no planning call sent.')
    total=0
    for piece in pieces:
        symbols=[alphabet[b] for b in piece.encode('utf-8')]
        while len(symbols)>1:
            candidates=[(ranks.get((a,b),float('inf')),i) for i,(a,b) in enumerate(zip(symbols,symbols[1:]))]
            rank,index=min(candidates)
            if rank==float('inf'):break
            symbols[index:index+2]=[symbols[index]+symbols[index+1]]
        total+=len(symbols)
    return total

def check_prompt(base,model,system,prompt,*,optional_context='',handle_catalogs=None):
    if any(marker in (system or '')+prompt for marker in ('<|im_start|>','<|im_end|>','<|endoftext|>')):
        raise PromptBudgetError('Literal model control tokens prevent reliable planner budgeting; no planning call sent.')
    alphabet,ranks=_tokenizer(base,model)
    running=_metadata(base,'/api/ps').get('models',[])
    active=next((m for m in running if m.get('name')==model or m.get('model')==model),None)
    # Ollama observed input clipping at 2050 with a 4096 runtime context. Stay
    # below half that context, including framing; do not confuse training context
    # with effective input capacity. A cold call uses the same conservative cap;
    # the native response is checked before its draft can enter validation.
    context=active.get('context_length') if active else None
    limit=min(2048,int(context)//2) if context else 2048
    # Fixed Qwen2 /generate framing; content tokenization counts literal control
    # token spellings conservatively as text, never under-counting them.
    framing=('system\n' if system else '')+'user\nassistant\n'
    fixed=content_tokens(system or '',alphabet,ranks)+content_tokens(framing,alphabet,ranks)+(7 if system else 4)
    count=fixed+content_tokens(prompt,alphabet,ranks)
    omitted=count>limit and bool(optional_context) and optional_context in prompt
    if omitted:
        count=fixed+content_tokens(prompt.replace(optional_context,'',1),alphabet,ranks)
    record={'input_tokens':count,'effective_input_limit':limit,'runtime_context_length':context,'model':model,'fits':count<=limit}
    if handle_catalogs:
        canonical, experimental = handle_catalogs
        canonical_tokens = content_tokens(canonical, alphabet, ranks)
        handle_tokens = content_tokens(experimental, alphabet, ranks)
        record.update(handle_catalog_tokens=handle_tokens,
                      handle_catalog_token_delta=handle_tokens-canonical_tokens)
    if omitted:record['optional_context_omitted']=True
    control=current_request.get()
    if control:control.data.setdefault('planner_prompt_budgets',[]).append(record)
    if count>limit:
        raise PromptBudgetError(f'Local planner input needs {count} tokens; safe effective limit is {limit}. Question, catalog, history and repair must fit together. No planning call sent; narrow the source/context or use a larger configured context.')
    return record
