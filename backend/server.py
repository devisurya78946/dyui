from fastapi import FastAPI, APIRouter, HTTPException, Depends, status, Form, BackgroundTasks
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from fastapi.staticfiles import StaticFiles
from fastapi.requests import Request
from dotenv import load_dotenv
from starlette.middleware.cors import CORSMiddleware
from motor.motor_asyncio import AsyncIOMotorClient
import os
import logging
import smtplib
import yagmail
import requests
import json
from pathlib import Path
from pydantic import BaseModel, Field, EmailStr
from typing import List, Optional, Dict, Any
import uuid
from datetime import datetime, timedelta, timezone
import jwt
from passlib.context import CryptContext
from bson import ObjectId
import asyncio
import random
from emergentintegrations.llm.chat import LlmChat, UserMessage

ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / '.env')

# MongoDB connection
mongo_url = os.environ['MONGO_URL']
client = AsyncIOMotorClient(mongo_url)
db = client[os.environ['DB_NAME']]

# Security setup
security = HTTPBearer()
pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
SECRET_KEY = os.environ.get('JWT_SECRET_KEY', 'your-secret-key-change-in-production')
ALGORITHM = "HS256"

# Email configuration
SMTP_SERVER = os.environ.get('SMTP_SERVER', 'smtp.gmail.com')
SMTP_PORT = int(os.environ.get('SMTP_PORT', '587'))
SMTP_EMAIL = os.environ.get('SMTP_EMAIL', '')
SMTP_PASSWORD = os.environ.get('SMTP_PASSWORD', '')

# reCAPTCHA configuration
RECAPTCHA_SECRET_KEY = os.environ.get('RECAPTCHA_SECRET_KEY', '')
RECAPTCHA_SITE_KEY = os.environ.get('RECAPTCHA_SITE_KEY', '')

# Create the main app without a prefix
app = FastAPI(title="SpendWise - Elite Expense Management API", version="2.0.0")

# Create a router with the /api prefix
api_router = APIRouter(prefix="/api")

# Pydantic Models
class User(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    email: EmailStr
    full_name: str
    role: str = "user"
    is_active: bool = True
    is_verified: bool = False
    verification_code: Optional[str] = None
    verification_code_expires: Optional[datetime] = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    dark_mode: bool = False
    currency: str = "USD"
    two_factor_enabled: bool = False

class UserCreate(BaseModel):
    email: EmailStr
    password: str
    full_name: str
    recaptcha_response: str

class UserLogin(BaseModel):
    email: EmailStr
    password: str
    recaptcha_response: str

class EmailVerificationRequest(BaseModel):
    email: EmailStr
    verification_code: str

class Token(BaseModel):
    access_token: str
    token_type: str
    user: User

class Transaction(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    user_id: str
    type: str  # 'income' or 'expense'
    amount: float
    category: str
    description: str
    date: datetime
    predicted_category: Optional[str] = None  # AI predicted
    smart_tags: List[str] = Field(default_factory=list)  # AI generated tags
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

class TransactionCreate(BaseModel):
    type: str
    amount: float
    category: Optional[str] = None  # Optional for AI categorization
    description: str
    date: datetime

class Budget(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    user_id: str
    category: str
    amount: float
    period: str  # 'monthly', 'yearly'
    start_date: datetime
    end_date: datetime
    alert_threshold: float = 80.0  # Alert when 80% spent
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

class BudgetCreate(BaseModel):
    category: str
    amount: float
    period: str
    start_date: datetime
    end_date: datetime
    alert_threshold: float = 80.0

class BudgetStatus(BaseModel):
    budget: Budget
    spent: float
    remaining: float
    percentage: float
    is_exceeded: bool
    is_alert_threshold_reached: bool

class AIInsights(BaseModel):
    spending_prediction: Dict[str, Any]
    savings_suggestions: List[str]
    financial_insights: List[str]
    category_breakdown: Dict[str, float]
    spending_trends: Dict[str, Any]

# Initialize LLM Chat
llm_chat = None
async def get_llm_chat():
    global llm_chat
    if llm_chat is None:
        llm_chat = LlmChat(
            api_key=os.environ.get('EMERGENT_LLM_KEY'),
            session_id="expense-management-ai",
            system_message="You are a professional financial advisor AI assistant specializing in expense management, budgeting, and financial insights. Provide actionable advice based on spending patterns and financial data."
        ).with_model("openai", "gpt-4o-mini")
    return llm_chat

# Helper functions
def hash_password(password: str) -> str:
    return pwd_context.hash(password)

def verify_password(plain_password: str, hashed_password: str) -> bool:
    return pwd_context.verify(plain_password, hashed_password)

def create_access_token(data: dict, expires_delta: Optional[timedelta] = None):
    to_encode = data.copy()
    if expires_delta:
        expire = datetime.now(timezone.utc) + expires_delta
    else:
        expire = datetime.now(timezone.utc) + timedelta(minutes=15)
    to_encode.update({"exp": expire})
    encoded_jwt = jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)
    return encoded_jwt

def generate_verification_code() -> str:
    return str(random.randint(100000, 999999))

async def send_verification_email(email: str, verification_code: str):
    """Send verification email using SMTP"""
    try:
        if SMTP_EMAIL and SMTP_PASSWORD:
            yag = yagmail.SMTP(SMTP_EMAIL, SMTP_PASSWORD)
            subject = "SpendWise - Email Verification"
            body = f"""
            <html>
                <body>
                    <h2>Welcome to SpendWise!</h2>
                    <p>Your verification code is: <strong>{verification_code}</strong></p>
                    <p>This code will expire in 10 minutes.</p>
                    <p>If you didn't request this, please ignore this email.</p>
                </body>
            </html>
            """
            yag.send(to=email, subject=subject, contents=body)
            return True
    except Exception as e:
        logging.error(f"Failed to send email: {e}")
        return False
    return False

async def verify_recaptcha(recaptcha_response: str) -> bool:
    """Verify reCAPTCHA response"""
    if not RECAPTCHA_SECRET_KEY:
        return True  # Skip validation if not configured
    
    try:
        response = requests.post(
            'https://www.google.com/recaptcha/api/siteverify',
            data={
                'secret': RECAPTCHA_SECRET_KEY,
                'response': recaptcha_response
            }
        )
        result = response.json()
        return result.get('success', False)
    except Exception as e:
        logging.error(f"reCAPTCHA verification failed: {e}")
        return False

async def get_current_user(credentials: HTTPAuthorizationCredentials = Depends(security)):
    try:
        payload = jwt.decode(credentials.credentials, SECRET_KEY, algorithms=[ALGORITHM])
        user_id: str = payload.get("sub")
        if user_id is None:
            raise HTTPException(status_code=401, detail="Invalid token")
    except jwt.PyJWTError:
        raise HTTPException(status_code=401, detail="Invalid token")
    
    user = await db.users.find_one({"id": user_id})
    if user is None:
        raise HTTPException(status_code=401, detail="User not found")
    return User(**user)

def prepare_for_mongo(data):
    """Convert datetime objects to ISO strings for MongoDB storage"""
    if isinstance(data, dict):
        for key, value in data.items():
            if isinstance(value, datetime):
                data[key] = value.isoformat()
            elif isinstance(value, list):
                data[key] = [prepare_for_mongo(item) if isinstance(item, dict) else item for item in value]
    return data

def parse_from_mongo(item):
    """Convert ISO strings back to datetime objects from MongoDB"""
    if isinstance(item, dict):
        for key, value in item.items():
            if isinstance(value, str) and key in ['date', 'created_at', 'start_date', 'end_date', 'verification_code_expires']:
                try:
                    item[key] = datetime.fromisoformat(value.replace('Z', '+00:00'))
                except:
                    pass
    return item

async def smart_categorize(description: str, amount: float, existing_categories: List[str]) -> Dict[str, Any]:
    """AI-powered expense categorization"""
    try:
        chat = await get_llm_chat()
        prompt = f"""
        Analyze this transaction and provide smart categorization:
        Description: {description}
        Amount: ${amount}
        
        Existing categories: {', '.join(existing_categories)}
        
        Please provide:
        1. The most appropriate category (prefer existing categories if suitable)
        2. 2-3 relevant tags for this transaction
        3. Brief reasoning for the categorization
        
        Respond in JSON format:
        {{
            "category": "suggested_category",
            "tags": ["tag1", "tag2", "tag3"],
            "reasoning": "brief explanation"
        }}
        """
        
        user_message = UserMessage(text=prompt)
        response = await chat.send_message(user_message)
        
        try:
            result = json.loads(response)
            return result
        except:
            # Fallback if JSON parsing fails
            return {
                "category": "Other",
                "tags": ["uncategorized"],
                "reasoning": "AI categorization unavailable"
            }
    except Exception as e:
        logging.error(f"Smart categorization failed: {e}")
        return {
            "category": "Other", 
            "tags": ["uncategorized"],
            "reasoning": "AI categorization failed"
        }

async def generate_ai_insights(user_id: str) -> AIInsights:
    """Generate AI-powered financial insights"""
    try:
        # Get user's transaction data
        transactions = await db.transactions.find({"user_id": user_id}).to_list(None)
        
        if not transactions:
            return AIInsights(
                spending_prediction={},
                savings_suggestions=["Start tracking your expenses to get personalized insights!"],
                financial_insights=["Add some transactions to receive AI-powered insights."],
                category_breakdown={},
                spending_trends={}
            )
        
        # Prepare data for AI analysis
        total_income = sum(t["amount"] for t in transactions if t["type"] == "income")
        total_expenses = sum(t["amount"] for t in transactions if t["type"] == "expense")
        
        # Category breakdown
        category_breakdown = {}
        for t in transactions:
            if t["type"] == "expense":
                category = t["category"]
                category_breakdown[category] = category_breakdown.get(category, 0) + t["amount"]
        
        chat = await get_llm_chat()
        prompt = f"""
        Analyze this user's financial data and provide insights:
        
        Total Income: ${total_income}
        Total Expenses: ${total_expenses}
        Balance: ${total_income - total_expenses}
        
        Spending by Category: {json.dumps(category_breakdown)}
        
        Recent Transactions: {json.dumps(transactions[-10:], default=str)}
        
        Please provide:
        1. Spending predictions for next month
        2. Top 3 savings suggestions
        3. Key financial insights
        4. Spending trend analysis
        
        Respond in JSON format:
        {{
            "spending_prediction": {{
                "next_month_estimated": 0,
                "highest_category": "category_name",
                "trend": "increasing/decreasing/stable"
            }},
            "savings_suggestions": ["suggestion1", "suggestion2", "suggestion3"],
            "financial_insights": ["insight1", "insight2", "insight3"],
            "spending_trends": {{
                "monthly_average": 0,
                "trend_direction": "up/down/stable"
            }}
        }}
        """
        
        user_message = UserMessage(text=prompt)
        response = await chat.send_message(user_message)
        
        try:
            ai_data = json.loads(response)
            return AIInsights(
                spending_prediction=ai_data.get("spending_prediction", {}),
                savings_suggestions=ai_data.get("savings_suggestions", []),
                financial_insights=ai_data.get("financial_insights", []),
                category_breakdown=category_breakdown,
                spending_trends=ai_data.get("spending_trends", {})
            )
        except:
            # Fallback response
            return AIInsights(
                spending_prediction={"next_month_estimated": total_expenses, "trend": "stable"},
                savings_suggestions=["Review your spending patterns", "Set up budgets for major categories", "Track small daily expenses"],
                financial_insights=["Your current balance is ${:.2f}".format(total_income - total_expenses)],
                category_breakdown=category_breakdown,
                spending_trends={"monthly_average": total_expenses, "trend_direction": "stable"}
            )
            
    except Exception as e:
        logging.error(f"AI insights generation failed: {e}")
        return AIInsights(
            spending_prediction={},
            savings_suggestions=["Unable to generate insights at this time"],
            financial_insights=["AI insights temporarily unavailable"],
            category_breakdown={},
            spending_trends={}
        )

# Root route
@api_router.get("/")
async def root():
    return {"message": "SpendWise Elite API is running!", "status": "healthy", "features": ["AI Insights", "Email Verification", "Smart Categorization"]}

# Authentication routes
@api_router.post("/auth/register", response_model=Dict[str, str])
async def register(user_data: UserCreate, background_tasks: BackgroundTasks):
    # Verify reCAPTCHA
    if not await verify_recaptcha(user_data.recaptcha_response):
        raise HTTPException(status_code=400, detail="reCAPTCHA verification failed")
    
    # Check if user exists
    existing_user = await db.users.find_one({"email": user_data.email})
    if existing_user:
        raise HTTPException(status_code=400, detail="Email already registered")
    
    # Generate verification code
    verification_code = generate_verification_code()
    verification_expires = datetime.now(timezone.utc) + timedelta(minutes=10)
    
    # Create new user
    hashed_password = hash_password(user_data.password)
    user = User(
        email=user_data.email,
        full_name=user_data.full_name,
        verification_code=verification_code,
        verification_code_expires=verification_expires
    )
    
    user_dict = user.dict()
    user_dict["password"] = hashed_password
    user_dict = prepare_for_mongo(user_dict)
    
    await db.users.insert_one(user_dict)
    
    # Send verification email
    background_tasks.add_task(send_verification_email, user_data.email, verification_code)
    
    return {"message": "Registration successful! Please check your email for verification code.", "email": user_data.email}

@api_router.post("/auth/verify-email", response_model=Token)
async def verify_email(verification_data: EmailVerificationRequest):
    user = await db.users.find_one({"email": verification_data.email})
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    
    if user["verification_code"] != verification_data.verification_code:
        raise HTTPException(status_code=400, detail="Invalid verification code")
    
    if datetime.fromisoformat(user["verification_code_expires"]) < datetime.now(timezone.utc):
        raise HTTPException(status_code=400, detail="Verification code expired")
    
    # Update user as verified
    await db.users.update_one(
        {"email": verification_data.email},
        {"$set": {"is_verified": True, "verification_code": None, "verification_code_expires": None}}
    )
    
    # Create access token
    user_obj = User(**parse_from_mongo(user))
    user_obj.is_verified = True
    access_token = create_access_token(
        data={"sub": user_obj.id}, expires_delta=timedelta(days=7)
    )
    
    return Token(access_token=access_token, token_type="bearer", user=user_obj)

@api_router.post("/auth/login", response_model=Token)
async def login(user_data: UserLogin):
    # Verify reCAPTCHA
    if not await verify_recaptcha(user_data.recaptcha_response):
        raise HTTPException(status_code=400, detail="reCAPTCHA verification failed")
    
    user = await db.users.find_one({"email": user_data.email})
    if not user or not verify_password(user_data.password, user["password"]):
        raise HTTPException(status_code=401, detail="Invalid credentials")
    
    if not user.get("is_verified", False):
        raise HTTPException(status_code=401, detail="Please verify your email before logging in")
    
    user_obj = User(**parse_from_mongo(user))
    access_token = create_access_token(
        data={"sub": user_obj.id}, expires_delta=timedelta(days=7)
    )
    
    return Token(access_token=access_token, token_type="bearer", user=user_obj)

# Transaction routes with AI features
@api_router.post("/transactions", response_model=Transaction)
async def create_transaction(transaction_data: TransactionCreate, current_user: User = Depends(get_current_user)):
    # Get existing categories for smart categorization
    existing_transactions = await db.transactions.find({"user_id": current_user.id}).to_list(None)
    existing_categories = list(set(t.get("category", "") for t in existing_transactions if t.get("category")))
    
    # Smart categorization if category not provided
    predicted_category = transaction_data.category
    smart_tags = []
    
    if not transaction_data.category and transaction_data.type == "expense":
        ai_result = await smart_categorize(transaction_data.description, transaction_data.amount, existing_categories)
        predicted_category = ai_result.get("category", "Other")
        smart_tags = ai_result.get("tags", [])
    
    transaction = Transaction(
        user_id=current_user.id,
        type=transaction_data.type,
        amount=transaction_data.amount,
        category=predicted_category,
        description=transaction_data.description,
        date=transaction_data.date,
        predicted_category=predicted_category if not transaction_data.category else None,
        smart_tags=smart_tags
    )
    
    transaction_dict = prepare_for_mongo(transaction.dict())
    await db.transactions.insert_one(transaction_dict)
    return transaction

@api_router.get("/transactions", response_model=List[Transaction])
async def get_transactions(current_user: User = Depends(get_current_user)):
    transactions = await db.transactions.find({"user_id": current_user.id}).sort("date", -1).to_list(1000)
    return [Transaction(**parse_from_mongo(transaction)) for transaction in transactions]

@api_router.get("/transactions/{transaction_id}", response_model=Transaction)
async def get_transaction(transaction_id: str, current_user: User = Depends(get_current_user)):
    transaction = await db.transactions.find_one({"id": transaction_id, "user_id": current_user.id})
    if not transaction:
        raise HTTPException(status_code=404, detail="Transaction not found")
    return Transaction(**parse_from_mongo(transaction))

@api_router.put("/transactions/{transaction_id}", response_model=Transaction)
async def update_transaction(transaction_id: str, transaction_data: TransactionCreate, current_user: User = Depends(get_current_user)):
    update_data = prepare_for_mongo(transaction_data.dict())
    result = await db.transactions.update_one(
        {"id": transaction_id, "user_id": current_user.id},
        {"$set": update_data}
    )
    
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Transaction not found")
    
    updated_transaction = await db.transactions.find_one({"id": transaction_id})
    return Transaction(**parse_from_mongo(updated_transaction))

@api_router.delete("/transactions/{transaction_id}")
async def delete_transaction(transaction_id: str, current_user: User = Depends(get_current_user)):
    result = await db.transactions.delete_one({"id": transaction_id, "user_id": current_user.id})
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Transaction not found")
    return {"message": "Transaction deleted successfully"}

# Enhanced Budget routes with alerts
@api_router.post("/budgets", response_model=Budget)
async def create_budget(budget_data: BudgetCreate, current_user: User = Depends(get_current_user)):
    budget = Budget(
        user_id=current_user.id,
        category=budget_data.category,
        amount=budget_data.amount,
        period=budget_data.period,
        start_date=budget_data.start_date,
        end_date=budget_data.end_date,
        alert_threshold=budget_data.alert_threshold
    )
    
    budget_dict = prepare_for_mongo(budget.dict())
    await db.budgets.insert_one(budget_dict)
    return budget

@api_router.get("/budgets", response_model=List[BudgetStatus])
async def get_budgets(current_user: User = Depends(get_current_user)):
    budgets = await db.budgets.find({"user_id": current_user.id}).to_list(1000)
    budget_statuses = []
    
    for budget_data in budgets:
        budget = Budget(**parse_from_mongo(budget_data))
        
        # Calculate spent amount for this budget
        spent = 0
        transactions = await db.transactions.find({
            "user_id": current_user.id,
            "type": "expense",
            "category": budget.category,
            "date": {
                "$gte": budget.start_date.isoformat(),
                "$lte": budget.end_date.isoformat()
            }
        }).to_list(1000)
        
        spent = sum(t["amount"] for t in transactions)
        remaining = budget.amount - spent
        percentage = (spent / budget.amount * 100) if budget.amount > 0 else 0
        is_exceeded = spent > budget.amount
        is_alert_threshold_reached = percentage >= budget.alert_threshold
        
        budget_statuses.append(BudgetStatus(
            budget=budget,
            spent=spent,
            remaining=remaining,
            percentage=percentage,
            is_exceeded=is_exceeded,
            is_alert_threshold_reached=is_alert_threshold_reached
        ))
    
    return budget_statuses

# AI Insights endpoint
@api_router.get("/ai-insights", response_model=AIInsights)
async def get_ai_insights(current_user: User = Depends(get_current_user)):
    return await generate_ai_insights(current_user.id)

# Enhanced Dashboard data with AI insights
@api_router.get("/dashboard")
async def get_dashboard_data(current_user: User = Depends(get_current_user)):
    # Get all transactions for the user
    transactions = await db.transactions.find({"user_id": current_user.id}).to_list(1000)
    
    total_income = sum(t["amount"] for t in transactions if t["type"] == "income")
    total_expenses = sum(t["amount"] for t in transactions if t["type"] == "expense")
    balance = total_income - total_expenses
    
    # Recent transactions (last 5)
    recent_transactions = await db.transactions.find({"user_id": current_user.id}).sort("date", -1).limit(5).to_list(5)
    recent_transactions = [Transaction(**parse_from_mongo(t)) for t in recent_transactions]
    
    # Category-wise expenses for pie chart
    expense_by_category = {}
    for t in transactions:
        if t["type"] == "expense":
            category = t["category"]
            expense_by_category[category] = expense_by_category.get(category, 0) + t["amount"]
    
    # Monthly spending trend (last 6 months)
    from collections import defaultdict
    monthly_data = defaultdict(lambda: {"income": 0, "expense": 0})
    
    for t in transactions:
        month_key = datetime.fromisoformat(t["date"]).strftime("%Y-%m")
        monthly_data[month_key][t["type"]] += t["amount"]
    
    # Sort months and get last 6
    sorted_months = sorted(monthly_data.keys())[-6:]
    monthly_trend = [
        {
            "month": month,
            "income": monthly_data[month]["income"],
            "expense": monthly_data[month]["expense"]
        }
        for month in sorted_months
    ]
    
    # Get AI insights
    ai_insights = await generate_ai_insights(current_user.id)
    
    return {
        "summary": {
            "total_income": total_income,
            "total_expenses": total_expenses,
            "balance": balance
        },
        "recent_transactions": recent_transactions,
        "expense_by_category": expense_by_category,
        "monthly_trend": monthly_trend,
        "ai_insights": ai_insights.dict()
    }

# User profile routes
@api_router.get("/profile", response_model=User)
async def get_profile(current_user: User = Depends(get_current_user)):
    return current_user

@api_router.put("/profile", response_model=User)
async def update_profile(full_name: str, dark_mode: bool, currency: str = "USD", current_user: User = Depends(get_current_user)):
    await db.users.update_one(
        {"id": current_user.id},
        {"$set": {"full_name": full_name, "dark_mode": dark_mode, "currency": currency}}
    )
    updated_user = await db.users.find_one({"id": current_user.id})
    return User(**parse_from_mongo(updated_user))

# System configuration endpoint
@api_router.get("/config")
async def get_config():
    return {
        "recaptcha_site_key": RECAPTCHA_SITE_KEY,
        "features": {
            "ai_insights": bool(os.environ.get('EMERGENT_LLM_KEY')),
            "email_verification": bool(SMTP_EMAIL and SMTP_PASSWORD),
            "recaptcha": bool(RECAPTCHA_SECRET_KEY)
        }
    }

# Include the router in the main app
app.include_router(api_router)

app.add_middleware(
    CORSMiddleware,
    allow_credentials=True,
    allow_origins=os.environ.get('CORS_ORIGINS', '*').split(','),
    allow_methods=["*"],
    allow_headers=["*"],
)

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

@app.on_event("shutdown")
async def shutdown_db_client():
    client.close()