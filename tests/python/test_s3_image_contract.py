from copy import deepcopy

import pytest
from pydantic import ValidationError

from pythoncontent.content_schema import validated_document
from pythoncontent.mock_data import sample_documents


def seed():
    return next(doc for doc in sample_documents().values() if doc['slug']=='elon-musk')


def test_s3_cover_and_gallery_store_keys_and_metadata_in_one_document():
    data=seed()
    asset={'kind':'s3','key':'tenants/default/images/elon-musk/one/original.jpg','alt':'Elon Musk portrait','variants':{'card':'tenants/default/images/elon-musk/one/card.webp','detail':'tenants/default/images/elon-musk/one/detail.webp'}}
    data.update(cover=asset,images=[{'id':'one','image':asset,'caption':'A portrait','width':640,'height':800}])
    saved=validated_document(data)
    assert saved['cover']==asset and saved['images']==data['images']


@pytest.mark.parametrize('key',['../secret.jpg','/photo.jpg','tenants/default/../other/photo.jpg','tenants//default/photo.jpg','photo.jpg\n','photo\\name.jpg','photo.svg','photo.html','photo','jpg','a'*1020+'.webp'])
def test_unsafe_s3_keys_are_rejected(key):
    data=seed()
    data['cover']={'kind':'s3','key':key,'alt':'Portrait'}
    with pytest.raises(ValidationError):
        validated_document(data)


def test_s3_ownership_checks_cover_related_images_and_variants():
    from pythoncontent.media_keys import assert_document_image_ownership
    data=seed()
    asset={'kind':'s3','key':'tenants/default/images/elon-musk/one/original.jpg','alt':'Portrait'}
    data['cover']=deepcopy(asset)
    assert_document_image_ownership(data,'default')
    data['cover']['key']='elon-musk_22.jpg'
    assert_document_image_ownership(data,'default')
    with pytest.raises(ValueError):
        assert_document_image_ownership(data,'people')
    for location in ('cover','related','gallery','variant'):
        data=seed()
        other={**asset,'key':'tenants/people/images/elon-musk/one/original.jpg'}
        if location=='cover':data['cover']=other
        elif location=='related':data['related'][0]['cover']=other
        elif location=='gallery':data['images']=[{'id':'one','image':other}]
        else:data['cover']={**asset,'variants':{'card':other['key']}}
        with pytest.raises(ValueError):
            assert_document_image_ownership(data,'default')


def test_gallery_ids_are_unique_and_default_is_empty():
    data=seed()
    assert validated_document(data)['images']==[]
    item={'id':'same','image':{'kind':'image','src':'https://example.com/photo.jpg','alt':'Portrait'}}
    data['images']=[item,deepcopy(item)]
    with pytest.raises(ValidationError):
        validated_document(data)
