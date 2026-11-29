from copy import deepcopy

import pytest
from pydantic import ValidationError

from pythoncontent.content_schema import validated_document


def typed_document(kind='article', slug='example'):
    document = {
        'schema_version':1,'kind':kind,'slug':slug,'title':'Example content',
        'category':'Technology','summary':'A short summary.','intro':'A longer introduction.',
        'cover':{'kind':'monogram','initials':'EX','tone':'sage'},
        'sections':[{'id':'overview','title':'Overview','paragraphs':['Description from the document.']}],
        'sources':[],'seo':{'title':'Example SEO','description':'Example description'},
    }
    if kind=='article':
        document.update(author='An Author',reading_minutes=4,published='2026-10-10')
    elif kind=='product':
        document.update(brand='Example Brand',model='Model One',
                        specifications=[{'label':'Weight','value':'1 kg'}],
                        features=['Portable'],price={'amount':'129.99','currency':'USD'},
                        availability='in_stock',purchase_url='https://example.com/product')
    return document


@pytest.mark.parametrize('kind',['article','product'])
def test_validates_self_contained_typed_document(kind):
    document = typed_document(kind)
    saved = validated_document(document)
    assert saved['kind']==kind and saved['title']==document['title']
    assert saved['sections']==document['sections']
    assert saved['images']==[] and saved['related']==[] and saved['tags']==[]
    assert 'name' not in saved and 'facts' not in saved
    if kind=='product':
        assert saved['price']['amount']=='129.99'


@pytest.mark.parametrize('patch',[
    {'kind':'unknown'}, {'template':'../../secret.html'}, {'title':''},
    {'reading_minutes':0}, {'published':'bad date'},
    {'price':{'amount':'-1','currency':'USD'}},
    {'price':{'amount':'NaN','currency':'USD'}},
    {'price':{'amount':'10','currency':'usd'}},
    {'purchase_url':'javascript:alert(1)'},
])
def test_rejects_unknown_types_templates_and_invalid_type_fields(patch):
    kind='product' if any(key in patch for key in ('price','purchase_url')) else 'article'
    with pytest.raises(ValidationError):
        validated_document({**typed_document(kind),**patch})


@pytest.mark.parametrize('kind',['article','product'])
def test_type_specific_fields_cannot_leak_to_other_types(kind):
    data=typed_document(kind)
    data['role']='Not a biography'
    with pytest.raises(ValidationError):
        validated_document(data)


@pytest.mark.parametrize('kind',['article','product'])
def test_common_identity_and_anchor_uniqueness(kind):
    data=typed_document(kind)
    for patch in ({'sections':[{'id':'main','title':'Reserved','paragraphs':['Text']}]},
                  {'tags':[{'slug':'same','label':'One'},{'slug':'same','label':'Two'}]},
                  {'related':[{'kind':kind,'slug':data['slug'],'title':'Self','category':'Technology',
                               'summary':'Self','cover':data['cover']}]}):
        with pytest.raises(ValidationError):
            validated_document({**deepcopy(data),**patch})
