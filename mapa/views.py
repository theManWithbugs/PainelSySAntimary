import json
import logging
import re
import secrets
import hashlib
import os
import time
from pathlib import Path
from urllib.parse import urlencode

import requests
from django.http import HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse

from mapa.firebase_data import (
    DISPLAY_FIELDS,
    FirebaseConfigurationError,
    FirebaseUnavailable,
    get_cadastros_summary,
    get_morador_edit_data,
    get_morador_detail,
    get_moradores,
    save_morador,
)


logger = logging.getLogger(__name__)
MAP_ACCESS_PIN = '1242'
MAP_ACCESS_SESSION_KEY = 'map_access_granted'
ADMIN_EDIT_PIN_SESSION_KEY = 'admin_edit_pin_granted'
ADMIN_EDIT_PIN = '2000'


def _cloudinary_upload(uploaded_file):
    cloud_name = os.environ.get('CLOUDINARY_CLOUD_NAME', '').strip()
    upload_preset = os.environ.get('CLOUDINARY_UPLOAD_PRESET', '').strip()
    api_key = os.environ.get('CLOUDINARY_API_KEY', '').strip()
    api_secret = os.environ.get('CLOUDINARY_API_SECRET', '').strip()
    if not cloud_name or not (upload_preset or (api_key and api_secret)):
        raise ValueError(
            'Configure CLOUDINARY_CLOUD_NAME e CLOUDINARY_UPLOAD_PRESET, '
            'ou as credenciais CLOUDINARY_API_KEY/CLOUDINARY_API_SECRET.'
        )

    fields = {}
    if upload_preset:
        fields['upload_preset'] = upload_preset
    else:
        timestamp = str(int(time.time()))
        fields['timestamp'] = timestamp
        fields['api_key'] = api_key
        signature_values = f'timestamp={timestamp}{api_secret}'
        fields['signature'] = hashlib.sha1(signature_values.encode()).hexdigest()

    response = requests.post(
        f'https://api.cloudinary.com/v1_1/{cloud_name}/image/upload',
        data=fields,
        files={'file': (uploaded_file.name, uploaded_file.read(), uploaded_file.content_type)},
        timeout=60,
    )
    payload = response.json()
    if not response.ok or not payload.get('secure_url'):
        raise ValueError(payload.get('error', {}).get('message', 'Falha ao enviar imagem ao Cloudinary.'))
    return {
        'url': payload['secure_url'],
        'nome': uploaded_file.name,
        'tipo': uploaded_file.content_type or payload.get('resource_type'),
        'caminho': payload.get('public_id', ''),
    }


def health_check(request):
    return HttpResponse('ok')


def home(request):
    if request.session.get(MAP_ACCESS_SESSION_KEY):
        return render(request, 'mapa/home.html')

    error = None
    if request.method == 'POST':
        pin = request.POST.get('pin', '')
        if len(pin) == 4 and pin.isascii() and pin.isdigit() and secrets.compare_digest(
            pin, MAP_ACCESS_PIN
        ):
            request.session.cycle_key()
            request.session[MAP_ACCESS_SESSION_KEY] = True
            return redirect('home')
        error = 'PIN inválido. Confira os quatro dígitos e tente novamente.'

    response = render(request, 'mapa/pin.html', {'error': error})
    response['Cache-Control'] = 'no-store'
    return response


def indicadores(request):
    if not request.session.get(MAP_ACCESS_SESSION_KEY):
        return redirect('home')
    response = render(request, 'mapa/indicadores.html')
    response['Cache-Control'] = 'no-store'
    return response


def administracao(request):
    if not request.session.get(ADMIN_EDIT_PIN_SESSION_KEY):
        error = None
        requested_record_id = (
            request.GET.get('id', '').strip()
            or request.POST.get('requested_record_id', '').strip()
        )
        if request.method == 'POST' and 'admin_pin' in request.POST:
            pin = request.POST.get('admin_pin', '')
            if len(pin) == 4 and pin.isascii() and pin.isdigit() and secrets.compare_digest(
                pin, ADMIN_EDIT_PIN
            ):
                request.session.cycle_key()
                request.session[ADMIN_EDIT_PIN_SESSION_KEY] = True
                requested_record_id = request.POST.get('requested_record_id', '').strip()
                if requested_record_id:
                    return redirect(f"{reverse('administracao')}?{urlencode({'id': requested_record_id})}")
                return redirect('administracao')
            error = 'PIN de administração inválido.'
        response = render(request, 'mapa/admin_pin.html', {
            'error': error,
            'requested_record_id': requested_record_id,
        })
        response['Cache-Control'] = 'no-store'
        return response

    message = None
    error = None
    record_id = request.GET.get('id', '').strip() or request.POST.get('record_id', '').strip()
    record = None
    edit_data = {}
    edit_fields = []
    if record_id:
        try:
            edit_record = get_morador_edit_data(record_id)
            if edit_record:
                edit_data = edit_record['data']
                if request.method == 'GET':
                    record = get_morador_detail(record_id)
        except (FirebaseConfigurationError, FirebaseUnavailable) as load_error:
            error = str(load_error)

    if request.method == 'POST' and 'nome' in request.POST:
        nome = request.POST.get('nome', '').strip()
        colonia = request.POST.get('colonia', '').strip()
        localizacao = request.POST.get('localizacao', '').strip()
        dados_adicionais = request.POST.get('dados_adicionais', '').strip()
        if not nome:
            error = 'Informe o nome.'
        elif not localizacao:
            error = 'Informe a localização no formato latitude, longitude.'
        else:
            try:
                extra = json.loads(dados_adicionais) if dados_adicionais else {}
                if not isinstance(extra, dict):
                    raise ValueError
            except (json.JSONDecodeError, ValueError):
                error = 'Dados adicionais devem ser um objeto JSON válido.'
            else:
                for protected_field in ('nome', 'colonia', 'localizacao'):
                    extra.pop(protected_field, None)
                data = {
                    **extra,
                    'nome': nome,
                    'colonia': colonia,
                    'localizacao': localizacao,
                }
                existing_images = edit_data.get('imagens')
                if not isinstance(existing_images, list):
                    existing_images = []
                kept_images = [
                    image for image in existing_images
                    if isinstance(image, dict)
                ]
                try:
                    for uploaded_file in request.FILES.getlist('novas_imagens'):
                        kept_images.append(_cloudinary_upload(uploaded_file))
                except (ValueError, requests.RequestException) as upload_error:
                    error = str(upload_error)
                if request.FILES.getlist('novas_imagens'):
                    data['imagens'] = kept_images
                for field_name, _label in DISPLAY_FIELDS:
                    if field_name in ('nome', 'colonia'):
                        continue
                    if field_name not in request.POST:
                        continue
                    value = request.POST.get(field_name, '').strip()
                    if isinstance(edit_data.get(field_name), list):
                        value = [
                            item.strip()
                            for item in re.split(r'[,\n]', value)
                            if item.strip()
                        ]
                    elif isinstance(edit_data.get(field_name), dict):
                        try:
                            value = json.loads(value) if value else None
                        except json.JSONDecodeError:
                            error = f'O campo {field_name} deve conter JSON válido.'
                            break
                    elif isinstance(edit_data.get(field_name), bool):
                        value = value.lower() in ('1', 'true', 'sim', 'yes', 'on')
                    elif isinstance(edit_data.get(field_name), (int, float)):
                        try:
                            value = float(value) if '.' in value else int(value)
                        except ValueError:
                            pass
                    data[field_name] = value
                resident_pattern = re.compile(r'^resident_(\d+)_(.+)$')
                residents_by_index = {}
                for key, value in request.POST.items():
                    match = resident_pattern.match(key)
                    if not match:
                        continue
                    index = int(match.group(1))
                    residents_by_index.setdefault(index, {})[match.group(2)] = value.strip()
                if 'resident_present' in request.POST:
                    residents = []
                    for index in sorted(residents_by_index):
                        resident = residents_by_index[index]
                        if any(resident.values()):
                            residents.append({
                                key: value
                                for key, value in resident.items()
                                if value
                            })
                    data['moradores'] = residents
                if error:
                    pass
                else:
                    try:
                        saved_id = save_morador(record_id, data)
                        message = 'Cadastro salvo com sucesso no Firebase.'
                        record_id = saved_id
                        try:
                            record = get_morador_detail(saved_id)
                            edit_record = get_morador_edit_data(saved_id)
                            edit_data = edit_record['data'] if edit_record else {}
                        except (FirebaseConfigurationError, FirebaseUnavailable):
                            record = None
                    except (FirebaseConfigurationError, FirebaseUnavailable) as save_error:
                        error = str(save_error)

    if record_id and not edit_data:
        try:
            edit_record = get_morador_edit_data(record_id)
            edit_data = edit_record['data'] if edit_record else {}
        except (FirebaseConfigurationError, FirebaseUnavailable) as load_error:
            if not error:
                error = str(load_error)

    for field_name, label in DISPLAY_FIELDS:
        if field_name in ('nome', 'colonia'):
            continue
        value = edit_data.get(field_name, '')
        if isinstance(value, dict):
            value = json.dumps(value, ensure_ascii=False)
            is_json = True
            is_list = False
        elif isinstance(value, list):
            value = ', '.join(str(item) for item in value)
            is_json = False
            is_list = True
        elif isinstance(value, bool):
            value = 'Sim' if value else 'Não'
            is_json = False
            is_list = False
        else:
            value = '' if value is None else str(value)
            is_json = False
            is_list = False
        edit_fields.append({
            'name': field_name,
            'label': label,
            'value': value,
            'is_json': is_json,
            'is_list': is_list,
        })

    resident_rows = []
    residents = edit_data.get('moradores')
    if not isinstance(residents, list):
        residents = []
    resident_field_labels = (
        ('nome', 'Nome'),
        ('dataNascimento', 'Data de nascimento'),
        ('escolaridade', 'Escolaridade'),
        ('estadoCivil', 'Estado civil'),
        ('genero', 'Gênero'),
        ('relacao', 'Relação familiar'),
    )
    for resident_index, resident in enumerate(residents):
        if not isinstance(resident, dict):
            continue
        resident_rows.append({
            'index': resident_index,
            'fields': [
                {
                    'name': key,
                    'label': label,
                    'value': '' if resident.get(key) is None else str(resident[key]),
                }
                for key, label in resident_field_labels
            ]
        })

    known_fields = {field_name for field_name, _label in DISPLAY_FIELDS}
    additional_data = {
        key: value
        for key, value in edit_data.items()
        if key not in known_fields
        and key not in ('localizacao', 'moradores', 'imagens')
    }
    additional_json = json.dumps(additional_data, ensure_ascii=False, indent=2) if additional_data else ''
    image_rows = [
        image
        for image in edit_data.get('imagens', [])
        if isinstance(image, dict) and image.get('url')
    ] if isinstance(edit_data.get('imagens'), list) else []

    try:
        records = get_moradores()
    except (FirebaseConfigurationError, FirebaseUnavailable) as load_error:
        records = []
        if not error:
            error = str(load_error)

    response = render(request, 'mapa/admin_edicoes.html', {
        'records': records,
        'record': record,
        'record_id': record_id,
        'edit_data': edit_data,
        'edit_fields': edit_fields,
        'resident_rows': resident_rows,
        'additional_json': additional_json,
        'image_rows': image_rows,
        'message': message,
        'error': error,
    })
    response['Cache-Control'] = 'no-store'
    return response

def moradores_api(request):
    if not request.session.get(MAP_ACCESS_SESSION_KEY):
        return JsonResponse(
            {'error': 'Informe o PIN para acessar os dados do mapa.'},
            status=403,
            headers={'Cache-Control': 'no-store'},
        )

    try:
        return JsonResponse({'moradores': get_moradores()}, headers={'Cache-Control': 'no-store'})
    except (FirebaseConfigurationError, FirebaseUnavailable) as error:
        logger.exception('Não foi possível carregar os moradores do Firestore.')
        return JsonResponse(
            {'error': str(error)},
            status=503,
            headers={'Cache-Control': 'no-store'},
        )


def indicadores_api(request):
    if not request.session.get(MAP_ACCESS_SESSION_KEY):
        return JsonResponse(
            {'error': 'Informe o PIN para acessar os dados do mapa.'},
            status=403,
            headers={'Cache-Control': 'no-store'},
        )

    try:
        return JsonResponse(get_cadastros_summary(), headers={'Cache-Control': 'no-store'})
    except (FirebaseConfigurationError, FirebaseUnavailable) as error:
        logger.exception('Não foi possível carregar o resumo dos cadastros do Firestore.')
        return JsonResponse(
            {'error': str(error)},
            status=503,
            headers={'Cache-Control': 'no-store'},
        )


def morador_detail_api(request, record_id):
    if not request.session.get(MAP_ACCESS_SESSION_KEY):
        return JsonResponse(
            {'error': 'Informe o PIN para acessar os dados do mapa.'},
            status=403,
            headers={'Cache-Control': 'no-store'},
        )

    try:
        record = get_morador_detail(record_id)
    except (FirebaseConfigurationError, FirebaseUnavailable) as error:
        logger.exception('Não foi possível carregar os detalhes do cadastro %s.', record_id)
        return JsonResponse(
            {'error': str(error)},
            status=503,
            headers={'Cache-Control': 'no-store'},
        )

    if record is None:
        return JsonResponse(
            {'error': 'O cadastro solicitado não foi encontrado.'},
            status=404,
            headers={'Cache-Control': 'no-store'},
        )
    return JsonResponse(record, headers={'Cache-Control': 'no-store'})
