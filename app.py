# -*- coding: utf-8 -*-
import os
import json
import traceback
from datetime import datetime
from flask import Flask, request, redirect, url_for, render_template_string
import gspread
from google.oauth2.service_account import Credentials
import urllib3

app = Flask(__name__)
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

SHEET_ID = "1NAO_sRLevFTpRgJ8z1st-rmrAsMYhiI69-NlRZ9ui8A"
SHEET_NAME = "Очередь"
CRED_PATH = r"C:\Users\samat\OneDrive\Desktop\templates\credentials.json"

def get_sheet():
    creds = Credentials.from_service_account_file(CRED_PATH, scopes=["https://www.googleapis.com/auth/spreadsheets", "https://www.googleapis.com/auth/drive"])
    client = gspread.authorize(creds)
    # Увеличиваем таймаут
    client.http_client.session.timeout = 60
    return client.open_by_key(SHEET_ID).worksheet(SHEET_NAME)

def get_blocks():
    sheet = get_sheet()
    all_values = sheet.get_all_values()
    
    blocks_dict = {}
    
    for idx, row in enumerate(all_values[1:], start=2):
        if len(row) < 3: continue
        
        date = str(row[0]).strip()
        para = str(row[1]).strip()
        subject = str(row[2]).strip()
        
        names = []
        for i in range(3, len(row)):
            val = str(row[i]).strip()
            if val: names.append(val)
            
        if not date or not para: continue

        key = (date, para)
        
        if key not in blocks_dict:
            blocks_dict[key] = {
                "date": date,
                "para": para,
                "subjects": {}
            }
        
        norm_subject = subject.lower().replace("питон", "python").strip()
        
        if norm_subject not in blocks_dict[key]["subjects"]:
            blocks_dict[key]["subjects"][norm_subject] = {
                "display_name": subject,
                "groups": []
            }
            
        # Добавляем группу, даже если она пустая (чтобы сохранить строку для вступления)
        blocks_dict[key]["subjects"][norm_subject]["groups"].append({
            "row_index": idx,
            "names": names
        })

    blocks_list = []
    for key, block in blocks_dict.items():
        subj_list = []
        for norm_subj, subj_data in block["subjects"].items():
            subj_list.append(subj_data)
        block["subjects"] = subj_list
        blocks_list.append(block)

    def parse_date(d):
        try:
            return datetime.strptime(d, "%d.%m")
        except:
            return datetime.max
            
    blocks_list.sort(key=lambda x: (parse_date(x["date"]), x["para"]))

    return blocks_list

def rebuild_table_rows():
    """Функция для уплотнения данных (чтобы не было пустых строк посередине)"""
    sheet = get_sheet()
    all_values = sheet.get_all_values()
    
    # Группируем строки по (Дата, Пара, Предмет)
    groups = {}
    for idx, row in enumerate(all_values[1:], start=2):
        if len(row) < 3: continue
        date, para, subject = str(row[0]).strip(), str(row[1]).strip(), str(row[2]).strip()
        if not date or not para: continue
        
        key = (date, para, subject)
        if key not in groups:
            groups[key] = []
        
        # Собираем непустые имена
        names = [str(x).strip() for x in row[3:] if str(x).strip()]
        if names:
            groups[key].append(names)
        else:
            # Если строка пустая, оставляем пустой список (место)
            groups[key].append([])

    # Теперь перезаписываем таблицу (начиная со 2-й строки)
    new_data = []
    for (date, para, subject), group_list in groups.items():
        # Убираем пустые списки (они "сдвинутся" в конец)
        non_empty = [g for g in group_list if g]
        empty_count = len(group_list) - len(non_empty)
        
        # Сначала пишем непустые группы
        for names in non_empty:
            new_data.append([date, para, subject] + names)
        # Потом пустые (чтобы оставалось место для новых)
        for _ in range(empty_count):
            new_data.append([date, para, subject, "", "", ""])

    # Очищаем старые данные (со 2-й строки) и записываем новые
    if new_data:
        sheet.batch_clear(["A2:Z1000"])
        sheet.update(values=new_data, range_name="A2")

TEMPLATE = """
<!doctype html><html lang="ru"><head><meta charset="utf-8">
<title>Очередь на сдачу</title>
<style>
    body { font-family: Arial, sans-serif; margin: 20px; background-color: #f9f9f9; }
    .container { max-width: 800px; margin: 0 auto; }
    .block { background: #fff; border: 1px solid #ddd; border-radius: 8px; padding: 20px; margin-bottom: 30px; box-shadow: 0 2px 4px rgba(0,0,0,0.05);}
    h2 { margin-top: 0; color: #333; border-bottom: 2px solid #007bff; padding-bottom: 10px; }
    h3 { color: #444; margin-top: 25px; margin-bottom: 10px; font-size: 18px;}
    table { border-collapse: collapse; width: 100%; text-align: left; margin-bottom: 15px; }
    th, td { border: 1px solid #ddd; padding: 10px; vertical-align: middle;}
    th { background: #f4f4f4; font-weight: bold; }
    .btn { padding: 6px 12px; cursor: pointer; background: #28a745; color: white; border: none; border-radius: 4px; font-size: 14px;}
    .btn:hover { background: #218838; }
    .btn-small { padding: 4px 8px; font-size: 12px; background: #17a2b8; }
    .btn-small:hover { background: #138496; }
    .btn-danger { background: #dc3545; color: white; padding: 2px 6px; font-size: 11px; margin-left: 5px;}
    .btn-danger:hover { background: #c82333; }
    .btn-delete-row { background: #ff9800; color: white; padding: 4px 8px; font-size: 12px; border: none; border-radius: 4px; cursor: pointer; margin-bottom: 5px;}
    .btn-delete-row:hover { background: #e68a00; }
    .form-group { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
    input[type="text"] { padding: 6px; font-size: 14px; border: 1px solid #ccc; border-radius: 4px; }
    .error { color: red; background: #ffe6e6; padding: 15px; border-radius: 5px; }
    .admin-panel { background: #fff; border: 2px dashed #007bff; border-radius: 8px; padding: 20px; margin-top: 40px; }
    .hint { font-size: 12px; color: #666; margin-top: 5px; }
    .name-item { display: inline-block; margin-right: 10px; }
</style>
</head>
<body>
<div class="container">
    <h1>Очередь на сдачу заданий</h1>

    {% for block in blocks %}
        <div class="block">
            <h2>Дата: {{ block.date }} | Пара: {{ block.para }}</h2>
            
            {% set ns = namespace(group_counter=1) %}
            
            {% for subj in block.subjects %}
                <h3>Сдают: {{ subj.display_name }}</h3>
                <table>
                    <tr>
                        <th width="40">№ группы</th>
                        <th>Состав группы</th>
                        <th width="200">Действие</th>
                    </tr>
                    {% for group in subj.groups %}
                    <tr>
                        <td>{{ ns.group_counter }}</td>
                        <td>
                            {% if group.names %}
                                {% for name in group.names %}
                                    <span class="name-item">
                                        {{ name }}
                                        <form method="POST" action="/delete_name" style="display:inline; margin:0;">
                                            <input type="hidden" name="row" value="{{ group.row_index }}">
                                            <input type="hidden" name="name" value="{{ name }}">
                                            <button type="submit" class="btn btn-danger" onclick="return confirm('Удалить {{ name }}?')" title="Удалить участника">✕</button>
                                        </form>
                                    </span>
                                {% endfor %}
                            {% else %}
                                <span style="color: #aaa; font-style: italic;">Свободно</span>
                            {% endif %}
                        </td>
                        <td>
                            {% if group.names %}
                                <form method="POST" action="/delete_group" style="display:inline; margin-bottom: 5px;" onsubmit="return confirm('Удалить всю группу?')">
                                    <input type="hidden" name="row" value="{{ group.row_index }}">
                                    <button type="submit" class="btn btn-delete-row">Удалить группу</button>
                                </form>
                            {% endif %}
                            
                            <form method="POST" action="/join_group" style="margin:0;">
                                <input type="hidden" name="row" value="{{ group.row_index }}">
                                <div class="form-group">
                                    <input type="text" name="name" placeholder="Ваше имя" required style="width: 80px; padding: 2px 5px; font-size: 12px;">
                                    <button type="submit" class="btn btn-small">Вступить</button>
                                </div>
                            </form>
                        </td>
                    </tr>
                    {% set ns.group_counter = ns.group_counter + 1 %}
                    {% endfor %}
                </table>

                <div style="margin-top: 10px; background: #f8f9fa; padding: 10px; border-radius: 5px;">
                    <strong>Создать новую группу по этому предмету:</strong>
                    <form method="POST" action="/add_group" style="margin-top: 5px;">
                        <input type="hidden" name="date" value="{{ block.date }}">
                        <input type="hidden" name="para" value="{{ block.para }}">
                        <input type="hidden" name="subject" value="{{ subj.display_name }}">
                        <div class="form-group">
                            <input type="text" name="names" placeholder="Иван, Петр, Анна" required style="width: 250px;">
                            <button type="submit" class="btn">Записаться</button>
                        </div>
                        <div class="hint">Введите имена всех участников вашей группы через запятую.</div>
                    </form>
                </div>
            {% endfor %}
        </div>
    {% endfor %}

    <div class="admin-panel">
        <h2>Добавить новую пару</h2>
        <form method="POST" action="/create_block">
            <div class="form-group" style="flex-wrap: wrap;">
                <input type="text" name="date" placeholder="Дата (14.12)" required>
                <input type="text" name="para" placeholder="Пара (ИТ)" required>
                <input type="text" name="subject" placeholder="Что сдают (Python)" required>
                <button type="submit" class="btn">Создать</button>
            </div>
        </form>
    </div>
</div>
</body></html>
"""

@app.route("/")
def index():
    try:
        blocks = get_blocks()
        return render_template_string(TEMPLATE, blocks=blocks)
    except Exception as e:
        return f"<div class='error'><b>Ошибка:</b> {e}<br><pre>{traceback.format_exc()}</pre></div>"

@app.route("/create_block", methods=["POST"])
def create_block():
    date = request.form["date"].strip()
    para = request.form["para"].strip()
    subject = request.form["subject"].strip()

    sheet = get_sheet()
    sheet.append_row([date, para, subject, "", "", ""])
        
    return redirect(url_for("index"))

@app.route("/add_group", methods=["POST"])
def add_group():
    try:
        date = request.form["date"].strip()
        para = request.form["para"].strip()
        subject = request.form["subject"].strip()
        names_input = request.form["names"].strip()
        
        names = [n.strip() for n in names_input.split(",") if n.strip()]
        if not names: return redirect(url_for("index"))
        
        sheet = get_sheet()
        row_data = [date, para, subject] + names[:10]
        sheet.append_row(row_data)
        
        # Уплотняем таблицу, чтобы удалить пустоты
        rebuild_table_rows()
            
        return redirect(url_for("index"))
    except Exception as e:
        return f"<div class='error'><b>Ошибка записи:</b> {e}<br><pre>{traceback.format_exc()}</pre></div>"

@app.route("/join_group", methods=["POST"])
def join_group():
    try:
        row_idx = int(request.form["row"])
        name = request.form["name"].strip()
        
        if not name: return redirect(url_for("index"))
        
        sheet = get_sheet()
        row_values = sheet.row_values(row_idx)
        
        col_to_update = None
        for i in range(3, 15):
            if i >= len(row_values) or not str(row_values[i]).strip():
                col_to_update = i + 1
                break
                
        if col_to_update:
            sheet.update_cell(row_idx, col_to_update, name)
            
        # Уплотняем таблицу
        rebuild_table_rows()
            
        return redirect(url_for("index"))
    except Exception as e:
        return f"<div class='error'><b>Ошибка записи:</b> {e}<br><pre>{traceback.format_exc()}</pre></div>"

@app.route("/delete_name", methods=["POST"])
def delete_name():
    try:
        row_idx = int(request.form["row"])
        name_to_delete = request.form["name"].strip()
        
        sheet = get_sheet()
        row_values = sheet.row_values(row_idx)
        
        for i in range(3, len(row_values)):
            if str(row_values[i]).strip() == name_to_delete:
                sheet.update_cell(row_idx, i + 1, "")
                break
                
        # Уплотняем таблицу после удаления
        rebuild_table_rows()
                
        return redirect(url_for("index"))
    except Exception as e:
        return f"<div class='error'><b>Ошибка удаления:</b> {e}<br><pre>{traceback.format_exc()}</pre></div>"

@app.route("/delete_group", methods=["POST"])
def delete_group():
    try:
        row_idx = int(request.form["row"])
        
        sheet = get_sheet()
        # Полностью очищаем строку
        sheet.delete_rows(row_idx)
        
        # Уплотняем таблицу
        rebuild_table_rows()
                
        return redirect(url_for("index"))
    except Exception as e:
        return f"<div class='error'><b>Ошибка удаления:</b> {e}<br><pre>{traceback.format_exc()}</pre></div>"

if __name__ == "__main__":
    import os
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)