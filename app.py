import os
import io
import qrcode
import base64
from datetime import datetime
from flask import Flask, render_template, request, redirect, url_for, flash, send_file, jsonify
from flask_login import LoginManager, login_user, logout_user, login_required, current_user
from flask_mail import Mail, Message
from dotenv import load_dotenv
from models import db, BenefitRequest, ContactMessage, User

load_dotenv()

basedir = os.path.abspath(os.path.dirname(__file__))

app = Flask(__name__)
app.config['SECRET_KEY'] = os.getenv('SECRET_KEY', 'dev-secret-key')

# Force /tmp for Vercel (read-only filesystem workaround)
if os.environ.get('VERCEL'):
    db_path = '/tmp/hiraa.db'
else:
    db_path = os.path.join(basedir, "instance", "hiraa.db")
    os.makedirs(os.path.dirname(db_path), exist_ok=True)

app.config['SQLALCHEMY_DATABASE_URI'] = os.getenv('SQLALCHEMY_DATABASE_URI', f'sqlite:///{db_path}')
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False

# Mail configuration (Gmail SMTP)
app.config['MAIL_SERVER'] = os.getenv('MAIL_SERVER', 'smtp.gmail.com')
app.config['MAIL_PORT'] = int(os.getenv('MAIL_PORT', 587))
app.config['MAIL_USE_TLS'] = os.getenv('MAIL_USE_TLS', 'True').lower() == 'true'
app.config['MAIL_USERNAME'] = os.getenv('MAIL_USERNAME', '')
app.config['MAIL_PASSWORD'] = os.getenv('MAIL_PASSWORD', '')
app.config['MAIL_DEFAULT_SENDER'] = os.getenv('MAIL_DEFAULT_SENDER', app.config['MAIL_USERNAME'])

db.init_app(app)
mail = Mail(app)

# Login configuration
login_manager = LoginManager()
login_manager.init_app(app)
login_manager.login_view = 'login'
login_manager.login_message = 'يرجى تسجيل الدخول للوصول إلى هذه الصفحة'
login_manager.login_message_category = 'info'

@login_manager.user_loader
def load_user(user_id):
    return User.query.get(int(user_id))

# The email that receives requests
ASSOCIATION_EMAIL = os.getenv('ASSOCIATION_EMAIL', app.config['MAIL_USERNAME'])


def send_status_email(req):
    """Send acceptance or rejection email to the user."""
    try:
        subject = f"تحديث بخصوص طلبكم رقم {req.tracking_id} - جمعية حراء"
        html_body = render_template('notification_email.html',
                                    status=req.status,
                                    name=req.first_name,
                                    last_name=req.last_name,
                                    tracking_id=req.tracking_id,
                                    national_id=req.national_id,
                                    city=req.city,
                                    website_url=url_for('index', _external=True),
                                    year=datetime.utcnow().year)
        
        msg = Message(subject, recipients=[req.email])
        msg.html = html_body
        mail.send(msg)
        return True
    except Exception as e:
        print(f"Error sending email: {e}")
        return False


def generate_qr_code(data):
    """Generate QR code as base64 string."""
    qr = qrcode.QRCode(version=1, box_size=4, border=2)
    qr.add_data(data)
    qr.make(fit=True)
    img = qr.make_image(fill_color="#1a5e3a", back_color="white")
    buffer = io.BytesIO()
    img.save(buffer, format='PNG')
    buffer.seek(0)
    return base64.b64encode(buffer.getvalue()).decode('utf-8')


def generate_pdf(request_data):
    """Generate PDF for benefit request using Playwright (most robust for Windows/Arabic)."""
    from playwright.sync_api import sync_playwright

    # Generate full URL for the QR code (pointing to the PDF in static folder)
    pdf_filename = f"{request_data.tracking_id}.pdf"
    try:
        pdf_url = url_for('static', filename=f'pdfs/{pdf_filename}', _external=True)
    except Exception:
        pdf_url = f"/static/pdfs/{pdf_filename}"
    
    qr_base64 = generate_qr_code(pdf_url)
    
    # Get absolute paths
    logo_path = os.path.abspath(os.path.join(app.root_path, 'static', 'images', 'logo.png'))
    stamp_path = os.path.abspath(os.path.join(app.root_path, 'static', 'images', 'stamp.png'))
    font_path = os.path.abspath(os.path.join(app.root_path, 'static', 'fonts', 'Cairo.ttf'))
    
    # Use file URLs for Playwright
    logo_uri = 'file:///' + logo_path.replace('\\', '/')
    stamp_uri = 'file:///' + stamp_path.replace('\\', '/')
    font_uri = 'file:///' + font_path.replace('\\', '/')
    
    html_content = render_template('pdf_template.html',
                                   req=request_data,
                                   qr_code=qr_base64,
                                   logo_uri=logo_uri,
                                   stamp_uri=stamp_uri,
                                   font_uri=font_uri,
                                   date=datetime.utcnow().strftime('%Y-%m-%d'))
    
    if os.environ.get('VERCEL'):
        pdf_dir = '/tmp/pdfs'
    else:
        pdf_dir = os.path.join(app.root_path, 'static', 'pdfs')
        
    os.makedirs(pdf_dir, exist_ok=True)
    pdf_path = os.path.abspath(os.path.join(pdf_dir, f'{request_data.tracking_id}.pdf'))
    
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page()
            page.set_content(html_content)
            # Wait a bit for images to load (local, so should be fast)
            page.wait_for_timeout(500) 
            page.pdf(path=pdf_path, format="A4", print_background=True)
            browser.close()
        return pdf_path
    except Exception as e:
        print(f"Error generating PDF: {e}")
        return None

# ==================== ROUTES ====================

@app.route('/')
def index():
    """Home page."""
    stats = {
        'beneficiaries': BenefitRequest.query.filter_by(status='accepted').count() or 1250,
        'volunteers': 85,
        'meals': 15000,
        'cities': 12
    }
    return render_template('index.html', stats=stats)


@app.route('/about')
def about():
    """About us page."""
    return render_template('about.html')


@app.route('/program')
def program():
    """Iftar program page."""
    return render_template('program.html')


@app.route('/request', methods=['GET', 'POST'])
def benefit_request():
    """Benefit request form."""
    if request.method == 'POST':
        # Server-side validation
        required_fields = ['first_name', 'last_name', 'national_id', 'phone', 'email',
                          'city', 'family_members', 'marital_status', 'address']
        
        for field in required_fields:
            if not request.form.get(field, '').strip():
                flash('يرجى ملء جميع الحقول المطلوبة', 'error')
                return redirect(url_for('benefit_request'))
        
        if not request.form.get('privacy_agree'):
            flash('يجب الموافقة على سياسة الخصوصية', 'error')
            return redirect(url_for('benefit_request'))
        
        # Validate national ID (Moroccan CIN format)
        national_id = request.form['national_id'].strip()
        if len(national_id) < 4 or len(national_id) > 20:
            flash('رقم البطاقة الوطنية غير صالح', 'error')
            return redirect(url_for('benefit_request'))
        
        # Validate phone
        phone = request.form['phone'].strip()
        if len(phone) < 10:
            flash('رقم الهاتف غير صالح', 'error')
            return redirect(url_for('benefit_request'))
        
        try:
            family_members = int(request.form['family_members'])
            if family_members < 1 or family_members > 50:
                raise ValueError
        except ValueError:
            flash('عدد أفراد الأسرة غير صالح', 'error')
            return redirect(url_for('benefit_request'))
        
        # Create benefit request
        new_request = BenefitRequest(
            tracking_id=BenefitRequest.generate_tracking_id(),
            first_name=request.form['first_name'].strip(),
            last_name=request.form['last_name'].strip(),
            national_id=national_id,
            phone=phone,
            email=request.form['email'].strip(),
            city=request.form['city'].strip(),
            family_members=family_members,
            marital_status=request.form['marital_status'].strip(),
            address=request.form['address'].strip(),
            description=request.form.get('description', '').strip(),
            status='pending'
        )
        
        db.session.add(new_request)
        db.session.commit()
        print(f"DEBUG: New request saved. Tracking ID: {new_request.tracking_id}")
        print(f"DEBUG: Current DB URI: {app.config['SQLALCHEMY_DATABASE_URI']}")
        
        # Generate PDF
        pdf_path = generate_pdf(new_request)
        new_request.pdf_path = pdf_path
        db.session.commit()
        print(f"DEBUG: PDF path updated: {pdf_path}")
        
        # Send email - Removed for privacy/Admin Dashboard reliance
        # email_sent = send_email_with_pdf(new_request, pdf_path)
        
        return render_template('request_success.html', tracking_id=new_request.tracking_id)
    
    return render_template('request.html')


@app.route('/contact', methods=['GET', 'POST'])
def contact():
    """Contact page."""
    if request.method == 'POST':
        name = request.form.get('name', '').strip()
        email = request.form.get('email', '').strip()
        subject = request.form.get('subject', '').strip()
        message_text = request.form.get('message', '').strip()
        
        if not all([name, email, subject, message_text]):
            flash('يرجى ملء جميع الحقول', 'error')
            return redirect(url_for('contact'))
        
        msg = ContactMessage(
            name=name,
            email=email,
            subject=subject,
            message=message_text
        )
        db.session.add(msg)
        db.session.commit()
        
        flash('تم إرسال رسالتك بنجاح! سنتواصل معك قريباً.', 'success')
        return redirect(url_for('contact'))
    
    return render_template('contact.html')


@app.route('/privacy')
def privacy():
    """Privacy policy page."""
    return render_template('privacy.html')


# ============= AUTH ROUTES =============

@app.route('/hiraa-private-access', methods=['GET', 'POST'])
def login():
    """Login page."""
    if current_user.is_authenticated:
        return redirect(url_for('admin'))
    
    if request.method == 'POST':
        username = request.form.get('username')
        password = request.form.get('password')
        remember = True if request.form.get('remember') else False
        
        user = User.query.filter_by(username=username).first()
        
        if not user or not user.check_password(password):
            flash('خطأ في اسم المستخدم أو كلمة المرور', 'error')
            return redirect(url_for('login'))
        
        login_user(user, remember=remember)
        return redirect(url_for('admin'))
    
    return render_template('login.html')


@app.route('/logout')
@login_required
def logout():
    """Logout action."""
    logout_user()
    flash('تم تسجيل الخروج بنجاح', 'success')
    return redirect(url_for('login'))


# ==================== ADMIN ROUTES ====================

@app.route('/hiraa-dashboard-secret')
@login_required
def admin():
    """Admin dashboard."""
    status_filter = request.args.get('status', 'all')
    
    if status_filter == 'all':
        requests_list = BenefitRequest.query.order_by(BenefitRequest.created_at.desc()).all()
    else:
        requests_list = BenefitRequest.query.filter_by(status=status_filter).order_by(
            BenefitRequest.created_at.desc()).all()
    
    messages = ContactMessage.query.order_by(ContactMessage.created_at.desc()).limit(10).all()
    
    stats = {
        'total': BenefitRequest.query.count(),
        'pending': BenefitRequest.query.filter_by(status='pending').count(),
        'accepted': BenefitRequest.query.filter_by(status='accepted').count(),
        'rejected': BenefitRequest.query.filter_by(status='rejected').count(),
        'messages': ContactMessage.query.count()
    }
    
    return render_template('admin.html',
                          requests=requests_list,
                          messages=messages,
                          stats=stats,
                          current_filter=status_filter)


@app.route('/hiraa-admin-secret/request/<int:request_id>/status', methods=['POST'])
@login_required
def update_request_status(request_id):
    """Update request status."""
    req = BenefitRequest.query.get_or_404(request_id)
    new_status = request.form.get('status')
    if new_status in ['pending', 'accepted', 'rejected']:
        req.status = new_status
        db.session.commit()
        
        # Send email notification if status is accepted or rejected
        if new_status in ['accepted', 'rejected']:
            send_status_email(req)
            
        flash(f'تم تحديث حالة الطلب {req.tracking_id} وإرسال إشعار للمستفيد', 'success')
    return redirect(url_for('admin'))


@app.route('/hiraa-admin-secret/request/<int:request_id>/pdf')
@login_required
def download_pdf(request_id):
    """Download or regenerate PDF."""
    req = BenefitRequest.query.get_or_404(request_id)
    
    if not req.pdf_path or not os.path.exists(req.pdf_path):
        req.pdf_path = generate_pdf(req)
        db.session.commit()
    
    if not req.pdf_path or not os.path.exists(req.pdf_path):
        flash('عذراً، لم يتم العثور على ملف PDF. يرجى المحاولة لاحقاً.', 'error')
        return redirect(url_for('admin'))
    
    return send_file(req.pdf_path, as_attachment=True,
                    download_name=f'{req.tracking_id}.pdf')


@app.route('/hiraa-admin-secret/request/<int:request_id>/delete', methods=['POST'])
@login_required
def delete_request(request_id):
    """Delete a request."""
    req = BenefitRequest.query.get_or_404(request_id)
    if req.pdf_path and os.path.exists(req.pdf_path):
        os.remove(req.pdf_path)
    db.session.delete(req)
    db.session.commit()
    flash('تم حذف الطلب بنجاح', 'success')
    return redirect(url_for('admin'))


# ==================== INIT ====================

with app.app_context():
    db.create_all()
    # Create default admin user if not exists
    admin_user = User.query.filter_by(username='admin').first()
    if not admin_user:
        admin_user = User(username='admin')
        admin_user.set_password('admin123')  # Default password, user should change it
        db.session.add(admin_user)
        db.session.commit()
        print("Default admin user created: admin / admin123")

if __name__ == '__main__':
    app.run(debug=True, port=5000)
