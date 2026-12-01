from django import template

register = template.Library()


@register.filter(name='call')
def call_method(obj, method_name_or_arg):
    """
    Call a method on an object or pass an argument.
    Usage: {{ object.method|call:arg }}
    """
    if hasattr(obj, '__call__'):
        # obj is already a method, call it with the argument
        return obj(int(method_name_or_arg))
    elif hasattr(obj, method_name_or_arg):
        # Get the method by name and call it
        method = getattr(obj, method_name_or_arg)
        if callable(method):
            return method()
        return method
    return ''


@register.filter(name='get_param')
def get_param(linelist, index):
    """
    Get parameter by index.
    
    For DB-backed configs: indices 0-8 map to ranks[0-8]
    For legacy file-based: indices 5-13 map to params[5-13]
    """
    try:
        idx = int(index)
        if isinstance(linelist, dict):
            # New DB-backed: use 'ranks' list with 0-8 indices
            if 'ranks' in linelist:
                if 0 <= idx < len(linelist['ranks']):
                    return linelist['ranks'][idx]
                return ''
            # Legacy file-based: use 'params' list
            elif 'params' in linelist and idx < len(linelist['params']):
                return linelist['params'][idx]
            return ''
        else:
            return linelist.get_param(idx)
    except (ValueError, AttributeError, KeyError, IndexError):
        return ''


@register.filter(name='get_mod_flag')
def get_mod_flag(linelist, index):
    """
    Get modification flag by index.
    
    For DB-backed configs: indices 0-8 map to mod_flags[0-8]
    For legacy file-based: indices 5-13 map to mod_flags[5-13]
    """
    try:
        idx = int(index)
        if isinstance(linelist, dict):
            if 'mod_flags' in linelist and idx < len(linelist['mod_flags']):
                return linelist['mod_flags'][idx]
            return False
        else:
            return linelist.get_mod_flag(idx)
    except (ValueError, AttributeError, KeyError, IndexError):
        return False


@register.filter(name='pprint')
def pprint_filter(value):
    """Pretty-print JSON/dict data"""
    import json
    try:
        return json.dumps(value, indent=2, sort_keys=True)
    except (TypeError, ValueError):
        return str(value)


REQUEST_TYPE_LABELS = {
    'extractall': 'Extract All',
    'extractelement': 'Extract Element',
    'extractstellar': 'Extract Stellar',
    'showline': 'Show Line',
    'showline_online': 'Show Line ONLINE',
}


@register.filter(name='request_type_label')
def request_type_label(value):
    """Human-readable name for Request.request_type.

    The stored value is the one the form posts and the one 'vald:'|add:type
    reverses against, so it cannot become a display name; the mapping lives here
    rather than in each template. An unknown value is shown as stored rather
    than hidden, which is what makes a bad row visible instead of blank.
    """
    return REQUEST_TYPE_LABELS.get(value, value)


@register.simple_tag
def rank_columns():
    """(header, full label) for each rank, in the order preselect5 uses."""
    from vald.ranks import RANKS
    return [(header, label) for _, header, label in RANKS]
